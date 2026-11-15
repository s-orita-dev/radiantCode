"""逐次的なタグ走査器。ツール呼び出しはブロック全体が届いてから解析する。"""

import json
import re

OPEN = "<tool_call>"
CLOSE = "</tool_call>"
FUNCTION_OPEN = "<function="
MAX_CALL_CHARS = 1024 * 1024
# パラメータ値に書かれた </function> を閉じタグと誤認しないよう、
# 直前が </parameter> か関数ヘッダー(引数なし)のものだけを閉じタグとみなす。
FUNCTION_CLOSE = re.compile(r"(?:</parameter>|^<function=[^>\n]*>)\s*</function>")
FUNCTION_CLOSE_LOOKBACK = 1024
# XML 形式の <tool_call> ブロックでは、直前が関数の閉じ(</function>)である </tool_call> だけを
# 閉じタグとみなす。パラメータ値(Write の content 等)に書かれた </tool_call> で切らないため。
XML_CALL_END = re.compile(r"(?:</parameter>|^\s*<function=[^>\n]*>)\s*</function>\s*\Z")
XML_HEADER = re.compile(r"\s*<function=([^>\n]+)>")
# Qwen3-Coder 形式は値の前後に改行を1つずつ置くため、それぞれ1つだけ取り除く。
XML_PARAM = re.compile(r"\s*<parameter=([^>\n]+)>\n?(.*?)\n?</parameter>", re.DOTALL)
XML_FOOTER = re.compile(r"\s*</function>\s*")
JSON_TYPES = {"integer", "number", "boolean", "array", "object", "null"}


def parse_call(value: str) -> dict:
    obj = json.loads(value)
    obj = obj.get("function", obj)
    name = obj.get("name")
    args = obj.get("arguments", obj.get("parameters", {}))
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(name, str) or not name or not isinstance(args, dict):
        raise ValueError("invalid tool name or arguments")
    return {"name": name, "input": args}


def _matches_type(value, kind: str) -> bool:
    # bool は int のサブクラスなので、数値型の判定から明示的に除外する。
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    return kind == "null" and value is None


def coerce_arguments(args: dict[str, str], schema: dict) -> dict:
    """XML 形式の値は常に文字列なので、非文字列型のスキーマに限り JSON として解釈する。"""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    result = {}
    for key, value in args.items():
        spec = properties.get(key)
        kinds = spec.get("type") if isinstance(spec, dict) else None
        kinds = kinds if isinstance(kinds, list) else [kinds]
        # 文字列を許す・型不明の場合は変換しない(Write の content="42" を数値にしないため)。
        if "string" in kinds or not JSON_TYPES.intersection(k for k in kinds if isinstance(k, str)):
            result[key] = value
            continue
        try:
            parsed = json.loads(value)
        except ValueError:
            result[key] = value
            continue
        result[key] = parsed if any(_matches_type(parsed, k) for k in kinds) else value
    return result


def parse_xml_call(value: str, schemas: dict[str, dict]) -> dict:
    header = XML_HEADER.match(value)
    if not header:
        raise ValueError("missing function header")
    name = header.group(1).strip()
    if not name:
        raise ValueError("empty tool name")
    args: dict[str, str] = {}
    pos = header.end()
    while match := XML_PARAM.match(value, pos):
        key = match.group(1).strip()
        if not key or key in args:
            raise ValueError("invalid or duplicated parameter")
        args[key] = match.group(2)
        pos = match.end()
    if not XML_FOOTER.fullmatch(value, pos):
        raise ValueError("unexpected content in function block")
    return {"name": name, "input": coerce_arguments(args, schemas.get(name, {}))}


def scan_fence(text: str, in_fence: bool, ticks: int) -> tuple[bool, int]:
    # ``` の連続(3個以上)が終わった時点でコードブロックの内外を切り替える。
    for char in text:
        if char == "`":
            ticks += 1
            continue
        if ticks >= 3:
            in_fence = not in_fence
        ticks = 0
    return in_fence, ticks


class FallbackParser:
    """本文に混入したツール呼び出しを抽出する。

    対応形式:
    - <tool_call>{JSON}</tool_call>
    - <tool_call><function=...>...</function></tool_call>(Qwen3-Coder の XML 形式)
    - 開始タグ <tool_call> が欠落した <function=...>...</function>[</tool_call>]
      モデルが開始タグを出し忘れることがあり、llama-server はこれを解析できない。
      誤検出を避けるため、行頭かつコードブロック外にあるものだけを対象にし、
      解析できなければ本文としてそのまま返す(実行はしない)。
    """

    def __init__(self, tools: list[dict] | None = None):
        self.schemas = {
            tool["name"]: tool.get("input_schema") or {}
            for tool in tools or []
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        }
        self.pending = ""
        self.mode: str | None = None
        self.calls: list[dict] = []
        self.invalid = False
        self.line_start = True
        self.in_fence = False
        self.ticks = 0
        self._reset_scan()

    def _reset_scan(self):
        self.scan_pos = 0
        self.in_string = False
        self.escaped = False
        self.xml: bool | None = None

    def _find_close(self, final: bool = False) -> int:
        if self.xml is None:
            stripped = self.pending.lstrip()
            if not stripped:
                return -1
            self.xml = stripped.startswith("<")
        if self.xml:
            start = max(0, self.scan_pos - len(CLOSE))
            while (end := self.pending.find(CLOSE, start)) >= 0:
                if XML_CALL_END.search(self.pending, max(0, end - FUNCTION_CLOSE_LOOKBACK), end):
                    return end
                start = end + 1
            self.scan_pos = len(self.pending)
            if final:
                # </function> を出し忘れた呼び出しは、終端で最初の </tool_call> を閉じタグとみなす。
                # 解析は失敗して invalid になるが、後続の本文や呼び出しまで巻き込んで捨てない。
                return self.pending.find(CLOSE)
            return -1
        # 新しく届いた文字を一度だけ走査し、途中までの閉じタグは保留する。
        # JSON 文字列内のタグはツール入力の一部として扱う。
        while self.scan_pos < len(self.pending):
            char = self.pending[self.scan_pos]
            if self.in_string:
                if self.escaped:
                    self.escaped = False
                elif char == "\\":
                    self.escaped = True
                elif char == '"':
                    self.in_string = False
            elif char == '"':
                self.in_string = True
            elif char == "<":
                if self.pending.startswith(CLOSE, self.scan_pos):
                    return self.scan_pos
                if CLOSE.startswith(self.pending[self.scan_pos :]):
                    break
            self.scan_pos += 1
        return -1

    def _find_function_close(self, final: bool) -> tuple[int, int] | None:
        match = FUNCTION_CLOSE.search(self.pending, max(0, self.scan_pos - FUNCTION_CLOSE_LOOKBACK))
        if not match:
            self.scan_pos = len(self.pending)
            return None
        rest = self.pending[match.end() :].lstrip()
        if rest.startswith(CLOSE):
            return match.end(), len(self.pending) - len(rest) + len(CLOSE)
        # 後続の </tool_call> が届く途中かもしれないので、ストリーム終端までは待つ。
        if not final and CLOSE.startswith(rest):
            return None
        return match.end(), match.end()

    def _find_open(self) -> tuple[int, str | None]:
        tag = self.pending.find(OPEN)
        pos = 0
        while (index := self.pending.find(FUNCTION_OPEN, pos)) >= 0:
            if 0 <= tag < index:
                break
            at_line = self.line_start if index == 0 else self.pending[index - 1] == "\n"
            if at_line and not scan_fence(self.pending[:index], self.in_fence, self.ticks)[0]:
                return index, "function"
            pos = index + 1
        return (tag, "tag") if tag >= 0 else (-1, None)

    def _partial_open(self) -> int:
        keep = 0
        for marker in (OPEN, FUNCTION_OPEN):
            for size in range(1, min(len(marker), len(self.pending) + 1)):
                if self.pending.endswith(marker[:size]):
                    keep = max(keep, size)
        return keep

    def _emit(self, output: list[str], text: str):
        if not text:
            return
        output.append(text)
        self.in_fence, self.ticks = scan_fence(text, self.in_fence, self.ticks)
        self.line_start = text.endswith("\n")

    def _check_size(self):
        if len(self.pending) > MAX_CALL_CHARS:
            raise ValueError("tool call exceeds buffer limit")

    def _process(self, final: bool) -> str:
        output: list[str] = []
        while self.pending:
            if self.mode == "tag":
                stripped = self.pending.lstrip()
                if not stripped:
                    break
                # <function= の途中までしか届いていなければ、判定せず続きを待つ。
                if not final and FUNCTION_OPEN.startswith(stripped):
                    break
                if not stripped.startswith(("{", FUNCTION_OPEN)):
                    # 本文中で <tool_call> に言及しただけ(直後が JSON でも <function= でもない。
                    # 「<tool_call></tool_call> で囲む」のような説明を含む)なら、呼び出しとみなさず
                    # タグごと本文として返す。以降の本文を破棄しないため。
                    self._emit(output, OPEN)
                    self.mode = None
                    self._reset_scan()
                    continue
                end = self._find_close(final)
                if end < 0:
                    self._check_size()
                    break
                payload = self.pending[:end]
                try:
                    if payload.lstrip().startswith("<"):
                        self.calls.append(parse_xml_call(payload, self.schemas))
                    else:
                        self.calls.append(parse_call(payload))
                except (ValueError, TypeError, AttributeError):
                    self.invalid = True
                self.pending = self.pending[end + len(CLOSE) :]
                self.mode = None
                self.line_start = True
                self._reset_scan()
            elif self.mode == "function":
                found = self._find_function_close(final)
                if not found:
                    self._check_size()
                    break
                payload_end, consume_end = found
                try:
                    self.calls.append(parse_xml_call(self.pending[:payload_end], self.schemas))
                    self.line_start = True
                except ValueError:
                    # 開始タグのない形式は確度が低いので、解析できなければ本文として残す。
                    self._emit(output, self.pending[:consume_end])
                self.pending = self.pending[consume_end:]
                self.mode = None
                self._reset_scan()
            else:
                start, mode = self._find_open()
                if mode:
                    self._emit(output, self.pending[:start])
                    # 開始タグなし形式はヘッダーも解析対象なので残す。
                    skip = len(OPEN) if mode == "tag" else 0
                    self.pending = self.pending[start + skip :]
                    self.mode = mode
                    self._reset_scan()
                    continue
                keep = 0 if final else self._partial_open()
                self._emit(output, self.pending[: len(self.pending) - keep])
                self.pending = self.pending[len(self.pending) - keep :]
                break
        return "".join(output)

    def feed(self, text: str) -> str:
        self.pending += text
        return self._process(final=False)

    def finish(self, *, literal: bool = False) -> str:
        output = "" if literal else self._process(final=True)
        if self.mode == "tag":
            if not literal:
                self.invalid = True
            rest = OPEN + self.pending if literal else ""
        else:
            # 閉じられなかった開始タグなし形式は呼び出しとみなさず、本文として返す。
            rest = self.pending
        self.pending = ""
        self.mode = None
        self._reset_scan()
        return output + rest
