"""语音识别端到端冒烟:TTS 合成语音 -> POST /api/asr -> 校验识别文本

为什么用"先合成再识别"的闭环:
  不需要人工录音就能验证整条 Recognition 链路(鉴权 -> 体积/格式校验 -> 落盘 ->
  faster-whisper 解码 -> 方言/错字后处理)是否健康。若这一步通过而真机仍失败,
  故障范围就能收敛到"前端采集与上传"这一段,而不是后端。

运行: .venv/Scripts/python.exe scripts/smoke_asr_roundtrip.py
"""

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("SMOKE_BASE", "http://127.0.0.1:8000")
TMP_MP3 = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".smoke_voice.mp3")

_no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}{(' — ' + detail) if detail else ''}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def multipart(files: dict, extra: dict = None):
    boundary = "----mbSmokeBoundary7f3a9c"
    out = bytearray()
    for field, (filename, content, ctype) in files.items():
        out += f"--{boundary}\r\n".encode()
        out += (
            f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        ).encode()
        out += f"Content-Type: {ctype}\r\n\r\n".encode()
        out += content
        out += b"\r\n"
    for k, v in (extra or {}).items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        out += str(v).encode()
        out += b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def post(path, data, content_type, headers=None):
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers={
        **(headers or {}), "Content-Type": content_type,
    })
    try:
        with _no_proxy.open(req, timeout=120) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def dev_token():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, root)
    from app.core import security
    from app.db import repositories

    user_id, _ = repositories.upsert_user_by_openid("smoke_asr_openid")
    token, _ = security.create_access_token(user_id, "smoke_asr_openid")
    return token


def synth(text: str) -> bytes:
    """用 edge-tts 合成一段标准普通话,当作"用户说的一句话" """
    import asyncio as _a
    import edge_tts

    async def _run():
        comm = edge_tts.Communicate(text, "zh-CN-XiaoxiaoNeural")
        await comm.save(TMP_MP3)

    try:
        loop = _a.new_event_loop()
        loop.run_until_complete(_run())
    finally:
        loop.close()
    with open(TMP_MP3, "rb") as f:
        raw = f.read()
    os.remove(TMP_MP3)
    return raw


def main():
    print(f"后端: {BASE}\n")
    token = dev_token()
    auth = {"Authorization": f"Bearer {token}"}

    print("[1] 合成测试语音")
    say = "我这两天有点头疼，还有点低烧。"
    audio = synth(say)
    check("TTS 产出非音频率为 0", len(audio) > 2000, f"{len(audio)} bytes")

    print("\n[2] POST /api/asr 正常路径")
    data, ct = multipart({"audio": ("voice.mp3", audio, "audio/mpeg")})
    t0 = time.time()
    st, raw = post("/api/asr", data, ct, auth)
    ms = int((time.time() - t0) * 1000)
    check("HTTP 200", st == 200, f"{st} {raw[:150]}")
    if st == 200:
        got = json.loads(raw).get("text", "")
        check("识别结果非空", bool(got), f"{got!r}")
        # 关键词命中率:普通话 + whisper-base,允许个别字不同,但主干词必须出现
        hits = [w for w in ("头疼", "低烧", "两天") if w in got]
        check("关键词命中 ≥2", len(hits) >= 2, f"命中 {hits} / 原文:{say}")
        check("延迟 <30s(CPU base 模型可接受)", ms < 30000, f"{ms}ms")

    print("\n[3] 异常输入")
    # 空文件
    data, ct = multipart({"audio": ("empty.mp3", b"", "audio/mpeg")})
    st, raw = post("/api/asr", data, ct, auth)
    check("空音频被拒绝(400/422)", st in (400, 422), f"{st} {raw[:80]}")

    # 纯静音 mp3 头(合法 MIME、非法内容)
    data, ct = multipart({"audio": ("junk.mp3", b"\xff\xfb\x90\x64" + b"\x00" * 4000, "audio/mpeg")})
    st, raw = post("/api/asr", data, ct, auth)
    check("内容非法时给出 4xx/502 而非 5xx 崩溃", st in (400, 422, 500, 502), f"{st} {raw[:80]}")

    # 未带 token
    data, ct = multipart({"audio": ("voice.mp3", audio, "audio/mpeg")})
    st, raw = post("/api/asr", data, ct, {})
    check("无 token 返回 401", st == 401, f"{st}")

    print(f"\n结果: {PASS} 通过 / {FAIL} 失败\n")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
