import json
import math


def estimate_tokens(value, chars_per_token: float = 3.0) -> int:
    """文字数からトークン数を見積もる(token_estimator="chars" 用)。

    英数字・記号は chars_per_token 文字で1トークンだが、日本語などの非ASCII文字は
    1文字で1トークン前後になる。一律に割ると日本語の会話を約3分の1に過小評価し、
    EoCC が発火する前にコンテキストを超えるため、非ASCII文字は1文字1トークンで数える
    (過大評価側に倒す)。
    """
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    wide = len(text) - len(text.encode("ascii", "ignore"))
    return max(1, math.ceil((len(text) - wide) / chars_per_token + wide))


async def count_tokens(body: dict, config, upstream=None) -> int:
    # 生の JSON ではなく、実際のチャットテンプレート(ツール定義を含む)で数える。
    from radiant.proxy.convert_request import convert_request

    payload = convert_request({**body, "max_tokens": 1, "stream": False}, config)
    if config.eocc.token_estimator == "server" and upstream is not None:
        rendered = await upstream.post(
            "/apply-template",
            {k: payload[k] for k in ("messages", "tools", "chat_template_kwargs") if k in payload},
        )
        data = await upstream.post("/tokenize", {"content": rendered["prompt"]})
        return len(data["tokens"])
    return estimate_tokens(
        {k: payload[k] for k in ("messages", "tools") if k in payload}, config.eocc.chars_per_token
    )
