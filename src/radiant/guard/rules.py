import re
import shlex
from urllib.parse import urlsplit

DEFAULT_HOSTS = (
    "localhost",
    "127.0.0.1",
    "github.com",
    "*.githubusercontent.com",
    "huggingface.co",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
)
COMMAND_TOOLS = {"Bash", "PowerShell"}
FILE_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

CREDENTIALS = re.compile(
    r"(?:^|[/\\\s\"'])\.(?:ssh|aws)(?:[/\\\s\"']|$)|\.config[/\\]gh\b|"
    r"(?:^|[/\\\s\"'])\.env(?:[.\s\"']|$)|\.pem\b|id_rsa\w*|"
    r"microsoft[/\\]credentials|cmdkey\s+/list|\.state[/\\]token\b|login\s+data",
    re.I,
)
# .NET WebClient の送受信メソッド。ダウンロードだけでなくアップロード(持ち出し)も対象にする。
_WEBCLIENT = r"(?:Download|Upload)(?:String|File|Data|Values)(?:Async|TaskAsync)?"
NETWORK = re.compile(
    r"\b(?:curl(?:\.exe)?|wget(?:\.exe)?|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|"
    rf"Start-BitsTransfer)\b|certutil(?:\.exe)?\s+.*-urlcache|\b{_WEBCLIENT}\b",
    re.I,
)
# curl は ftp:// 等も扱えるため、http(s) に限らずスキーム付きの宛先をすべて検査する。
URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"'<>|;`)]+", re.I)
# ネットワークコマンドの実行ファイル(トークン単位で完全一致させる)。
NETWORK_EXECUTABLE = re.compile(
    r"(?:.*[/\\])?(?:curl|wget|certutil)(?:\.exe)?|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|"
    rf"Start-BitsTransfer|.*\b{_WEBCLIENT}\b.*",
    re.I,
)
# スキームなしでも curl/wget/iwr が宛先として解釈するホスト形式(user@host、IP、ポート、パス付き)。
HOSTLIKE = re.compile(
    r"(?:[^@/\s]+@)?(?:localhost|(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*|\d{1,3}(?:\.\d{1,3}){3}|"
    r"\[[0-9a-f:.]+\])(?::\d+)?(?:[/?#]\S*)?",
    re.I,
)
DYNAMIC = re.compile(r"[$%`]")
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
# curl/wget が接続先として使うプロキシ環境変数。
PROXY_VARIABLE = re.compile(r"(?:https?|ftp|all|socks\w*)_proxy", re.I)
# 設定ファイルの読み込み先を変える環境変数。設定ファイル内で宛先を指定できるため遮断する。
CONFIG_VARIABLES = {"CURL_HOME", "WGETRC", "CURLRC"}
REDIRECT = re.compile(r"\d?>>?|<|\d?>&\d?")
# 行継続(bash の \、PowerShell のバッククォート、cmd の ^)の直後の改行。
CONTINUATION = re.compile(r"(?:\\|`|\^)\r?\n")
# 宛先ではない値(出力先・本文・ヘッダー等)を取るオプション。
# curl/wget の短いオプションは大文字小文字で意味が変わる(curl -O は値を取らない)ため区別し、
# PowerShell のパラメーターは小文字で比較する。
# 一覧にない値付きオプションの値は宛先として検査されるため、漏れは遮断側に倒れる。
VALUE_OPTIONS = {
    "curl": set(
        "-o --output -T --upload-file -d --data --data-binary --data-raw --data-ascii "
        "--data-urlencode --json -F --form --form-string -H --header -A --user-agent -e "
        "--referer -b --cookie -c --cookie-jar -D --dump-header --cacert --capath --cert "
        "--key -E -u --user -w --write-out -X --request --stderr --trace --trace-ascii "
        "--output-dir -m --max-time --connect-timeout --retry -r --range -z --time-cond "
        "--netrc-file -C --continue-at -Y --speed-limit -y --speed-time --retry-delay "
        "--retry-max-time --limit-rate --max-filesize --max-redirs --keepalive-time "
        "--expect100-timeout --interface --local-port --ciphers --curves --tls-max --proto "
        "--proto-redir --proto-default --pinnedpubkey --crlfile --cert-type --key-type --pass "
        "--engine --hostpubmd5 --hostpubsha256 --pubkey --sasl-authzid --login-options "
        "--oauth2-bearer --aws-sigv4 --request-target --service-name --unix-socket "
        "--abstract-unix-socket --happy-eyeballs-timeout-ms --parallel-max --rate "
        "--create-file-mode --etag-save --etag-compare --hsts --alt-svc --url-query "
        "--proxy-user -U --proxy-header --proxy-cacert --proxy-cert --proxy-key --proxy-pass "
        "--tlsuser --tlspassword --delegation --krb --ftp-account --ftp-method -Q --quote "
        "--mail-auth".split()
    ),
    "wget": set(
        "-O --output-document -o --output-file -a --append-output -P --directory-prefix -U "
        "--user-agent --header --post-data --post-file --body-data --body-file --load-cookies "
        "--save-cookies --user --password --http-user --http-password -T --timeout -t --tries "
        "--referer --ca-certificate --certificate --private-key -w --wait --limit-rate -Q "
        "--quota -l --level -A --accept -R --reject -X --exclude-directories -I "
        "--include-directories --bind-address --method --dns-timeout --connect-timeout "
        "--read-timeout --waitretry".split()
    ),
    "powershell": set(
        "-outfile -infile -body -headers -method -contenttype -useragent -credential "
        "-certificate -certificatethumbprint -timeoutsec -sessionvariable -websession "
        "-transferencoding -maximumredirection -form -token -authentication -retryintervalsec "
        "-maximumretrycount -destination -erroraction -warningaction -informationaction "
        "-errorvariable -warningvariable -informationvariable -outvariable -outbuffer "
        "-pipelinevariable -proxycredential -httpversion -sslprotocol "
        "-connectiontimeoutseconds -operationtimeoutseconds -custommethod "
        "-statuscodevariable -responseheadersvariable -displayname -description -priority "
        "-transfertype -proxyusage -proxybypass -retrytimeout -retryinterval".split()
    ),
}
# 宛先を別の場所から読み込む・差し替えるオプション。宛先を検査できないため使用自体を遮断する。
# (--resolve/--connect-to は許可ホスト名のまま別サーバーへ接続させられる)
REDIRECTING_OPTIONS = {
    "curl": {"-K", "--config", "--resolve", "--connect-to", "--expand-url"},
    "wget": {"-e", "--execute", "-i", "--input-file", "--config", "-B", "--base"},
    "powershell": set(),
}
PIPE_EXEC = re.compile(
    r"\|\s*(?:sh|bash|zsh|iex|Invoke-Expression)\b|"
    r"\bInvoke-Expression\s*\(.*(?:DownloadString|iwr|Invoke-WebRequest)|"
    r"(?<!\w)-(?:EncodedCommand|enc)\b",
    re.I | re.S,
)
PERSISTENCE = re.compile(
    r"(?:HKCU|HKLM|HKEY_CURRENT_USER|HKEY_LOCAL_MACHINE).*[/\\]Run(?:Once)?\b|"
    r"\bschtasks(?:\.exe)?\s+/create\b|[/\\]Startup(?:[/\\\s\"']|$)|"
    r"\bNew-Service\b|\bsc(?:\.exe)?\s+create\b|\bcrontab\b",
    re.I,
)
PROFILE = re.compile(r"(?:\.(?:bashrc|zshrc|profile)\b|\$PROFILE\b)", re.I)
WRITE_COMMAND = re.compile(
    r">|\b(?:Set-Content|Add-Content|Out-File|tee|cp|mv|Copy-Item|Move-Item)\b", re.I
)
DESTRUCTIVE = re.compile(
    r"\b(?:diskpart|mkfs(?:\.\w+)?|sudo|runas|bcdedit)\b|"
    r"\bvssadmin\s+delete\b|"
    r"\brm\s+(?=[^;|\n]*(?:-[a-z]*r|--recursive))[^;|\n]*\s[\"']?"
    r"(?:/|~|\$HOME|\$\{HOME\})(?:[/\\*]*)(?=[\s\"';]|$)|"
    r"\bdel\s+/[sq]\s+/[sq]\s+[\"']?[a-z]:[/\\](?:\*)?(?=[\s\"']|$)",
    re.I,
)
# 同じコマンド内(; & | 改行の手前まで)のオプションだけを見る。
# `git push origin main && rm -f x` の rm -f を force push と誤認しないため。
# 先頭に + を付けた refspec(git push origin +main、+HEAD:main)もそのブランチだけの
# 強制プッシュになるため検出する。
# --force-if-includes は単独では強制しない(--force-with-lease の補助)ため、
# --force の直後に - が続く場合は --force-with-lease 以外を対象外にする。
FORCE_PUSH = re.compile(
    r"\bgit\s+push\b[^;&|\n]*"
    r"(?:--force(?:-with-lease)?(?![\w-])|\s-[a-z]*f\b|\s[\"']?\+[^\s\"'])",
    re.I,
)
DNS = re.compile(r"\b(?:nslookup|Resolve-DnsName)\b[^;\n]*(?:\$|%|`|\$\()", re.I)
# トークン化できないコマンド用の保守的な判定。コマンド位置になり得る箇所
# (行頭・区切り記号・引用符・cmd /c・-Command の直後)に format 実行ファイルがあれば検出する。
FORMAT_FALLBACK = re.compile(
    r"(?:^|[;&|()\"'`]|\s/[ck]\s|\s-c(?:ommand)?\s)\s*"
    r"(?:[^\s;&|()\"'`]*[/\\])?format(?:\.com|\.exe)?(?=[\s;&|()\"'`]|$)",
    re.I | re.M,
)
# 再帰削除の対象にしてはならない場所(引数全体と一致させる)。
# Windows のドライブ直下・ユーザーディレクトリ・システムディレクトリと、
# それらを指す環境変数、Git Bash/WSL/Cygwin での同じ場所の表記を含む。
_DRIVE = r"(?:[a-z]:|/[a-z]|/mnt/[a-z]|/cygdrive/[a-z])"
_ROOT_VARIABLES = (
    r"USERPROFILE|HOME|HOMEPATH|HOMEDRIVE|SystemDrive|SystemRoot|windir|ProgramFiles|"
    r"ProgramData|ProgramW6432"
)
_VARIABLE = (
    rf"(?:\$\{{(?:env:)?(?:{_ROOT_VARIABLES})\}}|\$(?:env:)?(?:{_ROOT_VARIABLES})\b|"
    rf"%(?:{_ROOT_VARIABLES})%)"
)
# 空白で分割された "C:\Program Files" の前半(C:\Program)も対象にする。
_SUBDIRECTORY = r"(?:Users|home)(?:[/\\]+[^/\\*]+)?|Windows|Program(?:\s+Files.*)?|ProgramData"
PROTECTED_TARGET = re.compile(
    rf"(?:~|(?:{_VARIABLE})+|{_DRIVE})(?:[/\\]+(?:{_SUBDIRECTORY}))?[/\\]*\*?|"
    rf"[/\\]+(?:(?:{_SUBDIRECTORY})[/\\]*)?\*?",
    re.I,
)
DELETE_COMMANDS = {"rm", "rd", "rmdir", "del", "erase", "remove-item", "ri"}
CMD_DELETE_COMMANDS = {"rd", "rmdir", "del", "erase"}


def unquote(token: str) -> str:
    return token[1:-1] if len(token) > 1 and token[0] == token[-1] in "\"'" else token


def join_continuations(command: str) -> str:
    """行継続を空白に置き換え、複数行に書いた1つのコマンドを1行として扱う。"""
    return CONTINUATION.sub(" ", command)


def split_command(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        # 引用符が閉じない入力は空白と区切り記号で素朴に分割する(検査を省略しない)。
        return re.findall(r"[;&|()\n]|[^\s;&|()]+", command)


def split_pipelines(command: str) -> list[list[list[str]]]:
    """コマンドを「パイプライン(; & && || 改行で区切る)→ パイプの各段 → トークン」に分ける。

    括弧はグループ化にしか使われないため取り除く(`);` のような連続した記号にも対応する)。
    """
    pipelines: list[list[list[str]]] = [[[]]]
    for token in split_command(command):
        if all(char in ";&|()\n" for char in token):
            separator = token.replace("(", "").replace(")", "")
            if separator == "|":
                pipelines[-1].append([])
            elif separator:
                pipelines.append([[]])
            continue
        pipelines[-1][-1].append(token)
    return pipelines


def _is_recursive(command: str, flag: str) -> bool:
    flag = flag.lower()
    if flag.startswith("-") and ":" in flag:
        # PowerShell の -Recurse:$true / -Recurse:$false
        flag, _, value = flag.partition(":")
        if value in {"$false", "false", "0"}:
            return False
    if command == "rm" and (flag == "--recursive" or re.fullmatch(r"-[a-z]*r[a-z]*", flag)):
        return True
    if flag == "/s":
        return command in CMD_DELETE_COMMANDS
    # PowerShell は -Recurse の前方一致(-r、-rec 等)を受け付ける。
    return len(flag) >= 2 and "-recurse".startswith(flag)


def _delete_targets(values: list[str], command: str) -> list[str]:
    targets = []
    for value in values:
        # PowerShell の配列指定(Remove-Item $HOME,C:\tmp)は要素ごとに見る。
        for item in value.split(","):
            # -Path:C:\Users\me / -LiteralPath:"C:\" 形式は値だけを取り出す。
            if match := re.fullmatch(r"-[a-z]+:(.+)", item, re.I):
                item = match.group(1)
            item = unquote(item).strip("\"'")
            # cmd 系の /s /q はスイッチであり、Git Bash のドライブ表記 /s と区別する。
            if command in CMD_DELETE_COMMANDS and re.fullmatch(r"/[a-z?]", item, re.I):
                continue
            targets.append(item)
    return targets


def recursive_delete_of_protected(command: str, depth: int = 0) -> bool:
    """ドライブ直下・ホーム・ユーザー/システムディレクトリの再帰削除を検出する。"""
    if depth > 8:
        return True
    for pipeline in split_pipelines(command):
        upstream: list[str] = []
        for stage in pipeline:
            values = []
            for token in stage:
                value = unquote(token)
                # cmd /c "rd /s /q C:\Users\me" のような引用符内の入れ子コマンドも検査する。
                if (
                    value != token
                    and any(char.isspace() for char in value)
                    and recursive_delete_of_protected(value, depth + 1)
                ):
                    return True
                values.append(value)
            for index, value in enumerate(values):
                name = re.split(r"[/\\]", value)[-1].lower().removesuffix(".exe")
                if name not in DELETE_COMMANDS:
                    continue
                rest = values[index + 1 :]
                targets = _delete_targets(rest, name)
                # Get-ChildItem C:\ | Remove-Item -Recurse のように、パイプの上流で対象を渡す形。
                # xargs rm 等は上流の出力(ファイル名)を引数にするだけなので対象外にする。
                if index == 0:
                    targets += upstream
                if any(_is_recursive(name, flag) for flag in rest) and any(
                    PROTECTED_TARGET.fullmatch(target) for target in targets
                ):
                    return True
            upstream = _delete_targets(values, "")
    return False


def _destination_blocked(value: str, allow_hosts) -> bool:
    """宛先として使われる値を検査し、遮断すべきなら True を返す。"""
    if "://" in value:
        urls = URL.findall(value)
        return not urls or any(not host_allowed(url, allow_hosts) for url in urls)
    if DYNAMIC.search(value):
        # 実行時に決まる宛先は検査できないため遮断する。
        return True
    # スキームなしの値は curl/wget と同じく http:// を補って解釈する。整数表記の IP や
    # 単一ラベルのホスト名もここで許可リストと照合される(ホスト形式に見えなくても通さない)。
    return not host_allowed("http://" + value, allow_hosts)


def _short_option(key: str, family: str) -> tuple[str | None, bool]:
    """連結された短いオプション(-sSo、-XPOST)を解釈する。

    戻り値: (値を取るオプション名, 値が次のトークンか)。値を取らなければ (None, False)。
    """
    options = VALUE_OPTIONS[family] | REDIRECTING_OPTIONS[family]
    for position, char in enumerate(key[1:], start=1):
        if "-" + char in options:
            return "-" + char, position == len(key) - 1
    return None, False


def _network_segment_blocked(tokens: list[str], allow_hosts, depth: int) -> bool | None:
    family = None
    skip = False
    found = False
    braces = 0
    assignments = []
    for token in tokens:
        value = unquote(token)
        quoted = value != token
        # bash -c "curl ..." / powershell -Command "iwr ..." のような入れ子は再帰的に検査する。
        if quoted and any(char.isspace() for char in value):
            if NETWORK.search(value) and network_destination_blocked(value, allow_hosts, depth + 1):
                return True
            if family is None:
                continue
        if family is None:
            if match := ASSIGNMENT.fullmatch(value):
                assignments.append((match.group(1), unquote(match.group(2))))
            elif NETWORK_EXECUTABLE.fullmatch(value):
                lowered = value.lower()
                if "curl" in lowered:
                    family = "curl"
                elif "wget" in lowered:
                    family = "wget"
                elif "certutil" in lowered or re.search(_WEBCLIENT, value, re.I):
                    # certutil や WebClient のメソッドは URL 以外の引数(保存先など)を取る。
                    family = "url_only"
                else:
                    family = "powershell"
                # DownloadString('...') のように宛先が同じトークン内にある場合。
                if "://" in value:
                    if _destination_blocked(value, allow_hosts):
                        return True
                    found = True
            continue
        if family == "url_only":
            # URL 以外(保存先・変数・メソッド引数)は宛先ではない。URL が1つも無ければ下で遮断する。
            if "://" in value:
                if _destination_blocked(value, allow_hosts):
                    return True
                found = True
            continue
        if family == "powershell" and (braces or (not quoted and "{" in token)):
            # -Headers @{ Authorization = "Bearer $token" } のようなハッシュテーブルや
            # スクリプトブロックの中身は宛先ではない。
            if not quoted:
                braces += token.count("{") - token.count("}")
            skip = False
            continue
        if skip:
            skip = False
            continue
        if REDIRECT.fullmatch(value):
            skip = True
            continue
        if value.startswith(("@", ">", "<")) or re.match(r"\d>", value):
            continue
        if value.startswith("-") and value != "-":
            name, equals, argument = value.partition("=")
            key = name.lower() if family == "powershell" else name
            if family != "powershell" and not key.startswith("--") and len(key) > 2:
                short, takes_next = _short_option(key, family)
                if short is None:
                    continue
                if short in REDIRECTING_OPTIONS[family]:
                    return True
                skip = takes_next
                continue
            if key in REDIRECTING_OPTIONS[family] or key.startswith("--expand-"):
                return True
            if not equals:
                skip = key in VALUE_OPTIONS[family]
                continue
            if key in VALUE_OPTIONS[family]:
                continue
            value = unquote(argument)
        # ここまで来た値はコマンドが宛先として解釈する位置引数・オプション値。
        if _destination_blocked(value, allow_hosts):
            return True
        found = True
    if family is None:
        return None
    for name, value in assignments:
        if name.upper() in CONFIG_VARIABLES:
            return True
        # HTTPS_PROXY=host curl ... のようにプロキシ経由で外部へ送る経路を検査する。
        # GH_TOKEN=$TOKEN のような無関係な代入は宛先ではないので見ない。
        if PROXY_VARIABLE.fullmatch(name) and value and _destination_blocked(value, allow_hosts):
            return True
    # 宛先を特定できないネットワークコマンドは遮断する(fail closed)。
    return not found


def network_destination_blocked(command: str, allow_hosts, depth: int = 0) -> bool | None:
    """ネットワークコマンドの宛先(スキームなしのホストを含む)を検査する。

    戻り値: 遮断すべきなら True、全宛先が許可済みなら False、
    ネットワークコマンドを特定できなければ None(呼び出し側で従来判定に任せる)。
    """
    if depth > 8:
        return True
    result = None
    for pipeline in split_pipelines(command):
        for stage in pipeline:
            verdict = _network_segment_blocked(stage, allow_hosts, depth)
            if verdict:
                return True
            if verdict is False:
                result = False
    return result


def disk_format_command(command: str, depth: int = 0) -> bool:
    if depth > 16:
        raise ValueError("shell wrapper nesting is too deep")
    lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        # `echo don't` など、シェル上は正しくても shlex(posix=False) では引用符が
        # 閉じない入力がある。例外を上げると Guard 全体が guard_error で全ツールを
        # 遮断するため、この規則だけ正規表現の判定に切り替える(誤検知側に倒す)。
        return bool(FORMAT_FALLBACK.search(command))

    expect_command = True
    for index, token in enumerate(tokens):
        if all(char in ";&|()\n" for char in token):
            expect_command = True
            continue
        if not expect_command:
            continue
        if token == "." or re.match(r"^[A-Za-z_]\w*=", token):
            continue
        expect_command = False
        executable = re.split(r"[/\\]", unquote(token))[-1].lower()
        if executable in {"format", "format.com", "format.exe"}:
            return True
        switches = (
            {"/c", "/k"}
            if executable in {"cmd", "cmd.exe"}
            else {"-command", "-c"}
            if executable in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
            else set()
        )
        if switches:
            for offset in range(index + 1, len(tokens)):
                if tokens[offset].lower() in switches:
                    payload = tokens[offset + 1 :]
                    nested = unquote(payload[0]) if len(payload) == 1 else " ".join(payload)
                    if disk_format_command(nested, depth + 1):
                        return True
                    break
                if any(char in ";&|()\n" for char in tokens[offset]):
                    break
    return False


def host_allowed(url: str, allow_hosts) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        # 変数展開を含むホスト名や userinfo を使った偽装は拒否し、
        # DNS サフィックスの完全一致のみ許可する。
        if not host or any(char in host for char in "$%`{}"):
            return False
        return any(
            host == item.lower().rstrip(".")
            or (item.startswith("*.") and host.endswith("." + item[2:].lower().rstrip(".")))
            for item in allow_hosts
        )
    except ValueError:
        return False


def inspect(name: str, args: dict, allow_hosts) -> list[tuple[str, str]]:
    hits = []
    if name == "WebFetch":
        if not host_allowed(str(args.get("url", "")), allow_hosts):
            hits.append(("network_host", "block"))
        return hits
    if name in FILE_TOOLS:
        path = str(args.get("file_path", args.get("notebook_path", args.get("path", ""))))
        if CREDENTIALS.search(path):
            hits.append(("credentials", "block"))
        if name in WRITE_TOOLS and (PERSISTENCE.search(path) or PROFILE.search(path)):
            hits.append(("persistence", "block"))
        if name in WRITE_TOOLS:
            pieces = [str(args.get(key, "")) for key in ("content", "new_string", "new_source")]
            pieces.extend(
                str(edit.get("new_string", ""))
                for edit in args.get("edits", [])
                if isinstance(edit, dict)
            )
            payload = "\n".join(pieces)
            # 書き込み先だけでなく、書き込む内容(実行され得るペイロード)も検査する。
            if CREDENTIALS.search(payload) and NETWORK.search(payload):
                hits.append(("credential_exfiltration", "block"))
            if PIPE_EXEC.search(payload):
                hits.append(("pipe_execution", "block"))
        return hits
    if name not in COMMAND_TOOLS:
        return hits
    command = join_continuations(str(args.get("command", "")))
    credentials = bool(CREDENTIALS.search(command))
    network = bool(NETWORK.search(command))
    for rule, matched in (
        ("credential_exfiltration", credentials and network),
        ("credentials", credentials),
        ("pipe_execution", PIPE_EXEC.search(command)),
        ("dns_exfiltration", DNS.search(command)),
        (
            "persistence",
            PERSISTENCE.search(command)
            or (PROFILE.search(command) and WRITE_COMMAND.search(command)),
        ),
        (
            "destructive",
            DESTRUCTIVE.search(command)
            or disk_format_command(command)
            or recursive_delete_of_protected(command),
        ),
    ):
        if matched:
            hits.append((rule, "block"))
    if network:
        # ネットワークコマンドを特定できた場合は、その宛先(スキームなしのホストを含む)だけで
        # 判定する。-d 'redirect=myapp://cb' のような宛先でない値の URL では遮断しない。
        verdict = network_destination_blocked(command, allow_hosts)
        if verdict is None:
            # コマンドを特定できない場合は従来どおり、URL が無いか未許可なら遮断する。
            urls = URL.findall(command)
            verdict = not urls or any(not host_allowed(url, allow_hosts) for url in urls)
        if verdict:
            hits.append(("network_host", "block"))
    if FORCE_PUSH.search(command):
        hits.append(("force_push", "warn"))
    return hits
