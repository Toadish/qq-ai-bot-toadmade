# -*- coding: utf-8 -*-
"""
test_ocr.py — 聊天图片 OCR 离线测试（本地 PaddleOCR 优先 + 视觉兜底）
=========================================================================
运行：..\..\websocket\.venv\Scripts\python.exe test_ocr.py

覆盖：预处理、乱码占比、本地识别（注入引擎）/无字转视觉描述/乱码转视觉原图
     重试、失败降级、截断、私聊全量、群聊门控、未启用时整体关闭、
     真实 PaddleOCR 冒烟（未安装则跳过）。
"""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))  # 工作区根

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from PIL import Image, ImageDraw, ImageFont        # noqa: E402
from brain.brain import ChatBrain                  # noqa: E402
from brain.ocr import ImageReader, garbled_ratio   # noqa: E402

os.environ.setdefault("OCR_TEST_KEY", "sk-ocr-test")


class FakeVision:
    """假视觉模型：记录调用；按序返回预设文本。"""

    def __init__(self, texts=("识别出来的文字",)):
        self.texts = list(texts)
        self.calls = []

    async def chat(self, messages, response_format=None, max_tokens=None):
        self.calls.append(messages)
        return self.texts.pop(0), {"total_tokens": 100}

    async def close(self):
        pass


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def chat(self, messages, response_format=None, max_tokens=None):
        self.calls.append(messages[-1]["content"])
        return json.dumps({"reply": False}, ensure_ascii=False), {"total_tokens": 10}

    async def close(self):
        pass


class FakeTimesource:
    def __init__(self):
        from datetime import datetime
        self.dt = datetime(2026, 11, 27, 10, 0)

    def last_known(self):
        return self.dt

    def observe_event_time(self, ts):
        pass

    async def refresh(self):
        pass

    async def close(self):
        pass


class FakeChannel:
    def __init__(self):
        self.sent = []
        self.sender = self

    async def send(self, message):
        self.sent.append(message)


def _make_png(path, size=(3000, 1500)):
    Image.new("RGB", size, (200, 180, 160)).save(path)
    return path


def t_preprocess():
    import io as _io
    tmp = Path(tempfile.mkdtemp())
    png = _make_png(tmp / "big.png", size=(3000, 1500))
    out = ImageReader.preprocess(png.read_bytes())
    img = Image.open(_io.BytesIO(out))
    assert img.format == "JPEG"
    assert max(img.size) <= 1024, f"长边应压到 1024 以内，实际 {img.size}"
    assert len(out) < png.stat().st_size, "JPEG 压缩后应小于原图"
    small = _make_png(tmp / "small.png", size=(100, 100))
    out2 = ImageReader.preprocess(small.read_bytes())
    assert max(Image.open(_io.BytesIO(out2)).size) == 100
    print("PASS 预处理：长边压缩 + JPEG + 小图不放大")


def t_garbled_ratio_unit():
    assert garbled_ratio("正常中文 abc123。") == 0.0
    assert garbled_ratio("\ufffd\ufffd\ufffd\ufffd") == 1.0
    assert abs(garbled_ratio("\ufffd\ufffd" + "ab") - 0.5) < 1e-9   # 恰好 50% 不触发
    assert garbled_ratio("") == 0.0
    print("PASS 乱码占比：正常 0 / 全乱码 1 / 恰好 50% 不触发")


async def t_reader_local_first():
    tmp = Path(tempfile.mkdtemp())
    png = _make_png(tmp / "a.png")
    # 本地有字：直接返回，不调视觉模型
    r = ImageReader(local_engine=lambda data: "夜露死苦", max_chars=200)
    assert await r.read(str(png)) == ("文字", "夜露死苦")
    # 本地无字 + 视觉模型 → 图片描述（压缩图）
    v = FakeVision(["一张夜色下的庭院图"])
    r2 = ImageReader(client=v, local_engine=lambda data: "", max_chars=200)
    assert await r2.read(str(png)) == ("描述", "一张夜色下的庭院图")
    assert v.calls[0][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg")
    # 本地无字 + 无视觉模型 → 失败
    r3 = ImageReader(client=None, local_engine=lambda data: "", max_chars=200)
    assert await r3.read(str(png)) == (None, None)
    # 视觉兜底调用失败 → (None, None)
    class Boom:
        async def chat(self, messages, response_format=None, max_tokens=None):
            raise RuntimeError("网络炸了")

        async def close(self):
            pass
    r4 = ImageReader(client=Boom(), local_engine=lambda data: "", max_chars=200)
    assert await r4.read(str(png)) == (None, None)
    # 截断
    r5 = ImageReader(local_engine=lambda data: "很" * 500, max_chars=50)
    kind, out = await r5.read(str(png))
    assert kind == "文字" and len(out) == 50
    await r.close()
    await r2.close()
    await r3.close()
    await r4.close()
    await r5.close()
    print("PASS 本地优先：有字直出/无字转视觉描述/无兜底失败/兜底失败/截断")


async def t_garbled_fallback_uses_original():
    # 本地文字乱码占比超阈值 → 视觉模型用原图（PNG）重试识别
    tmp = Path(tempfile.mkdtemp())
    png = _make_png(tmp / "b.png")
    vision = FakeVision(["原图里的清晰文字"])
    r = ImageReader(client=vision,
                    local_engine=lambda data: "\ufffd" * 9 + "啊",
                    max_chars=200)
    kind, out = await r.read(str(png))
    assert (kind, out) == ("文字", "原图里的清晰文字")
    assert len(vision.calls) == 1
    url = vision.calls[0][0]["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/png"), "乱码重试必须用原图（原格式，不压缩）"
    await r.close()
    print("PASS 乱码回退：本地乱码 → 视觉模型原图重试（原格式）")


def _make_brain(vision=None, ocr_group_chance=None, group_meta_silence=None,
                ocr=None, ocr_local=None):
    tmp = Path(tempfile.mkdtemp())
    ws_dir = tmp / "websocket"
    ws_dir.mkdir()
    persona_dir = tmp / "personas" / "yotohime"
    persona_dir.mkdir(parents=True)
    (persona_dir / "system_prompt.md").write_text("你是妖刀姬。", encoding="utf-8")
    meta = {"display_name": "妖刀姬"}
    if group_meta_silence is not None:
        meta["group_silence_chance"] = group_meta_silence
    (persona_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    brain_cfg = {"collect_received_images": False}
    if ocr_group_chance is not None:
        brain_cfg["ocr_group_chance"] = ocr_group_chance
    if ocr_local is not None:
        brain_cfg["ocr_local"] = ocr_local
    llm_cfg = {"daily_budget_tokens": 100000, "warn_ratio": 0.8}
    if vision is not None:
        llm_cfg["vision"] = vision
    cfg = {
        "persona": {"slug": "yotohime", "owner_qq": "111"},
        "brain": brain_cfg,
        "requests": {"mode": "off", "friend": True, "group_add": True, "group_invite": True},
        "short_term": {"window_turns": 12, "summary_chunk_turns": 10,
                       "max_level1_summaries": 5, "level2_chunk_summaries": 4,
                       "max_level2_summaries": 3, "summary_max_chars": 300,
                       "context_budget_chars": 4000},
        "llm": llm_cfg,
        "mood": {},
        "proactive": {"enabled": True, "tick_seconds": 3600},
    }
    brain = ChatBrain(FakeChannel(), cfg, config_dir=ws_dir, store=None,
                      llm=FakeLLM(), timesource=FakeTimesource(), ocr=ocr)
    return brain, tmp


def _image_event(png, group=False, user_id=111):
    return json.dumps({
        "post_type": "message",
        "message_type": "group" if group else "private",
        **({"group_id": 222} if group else {}),
        "user_id": user_id,
        "message": [
            {"type": "text", "data": {"text": "看这张"}},
            {"type": "image", "data": {"file": str(png)}},
        ],
    }, ensure_ascii=False)


async def t_brain_private_ocr():
    # 私聊：每张都识别；本地文字 → 【图片文字】，本地无字+视觉兜底 → 【图片描述】
    vision = FakeVision(["一张夜色图"])
    brain, tmp = _make_brain(ocr=ImageReader(client=vision,
                                             local_engine=lambda d: "夜露死苦",
                                             max_chars=200))
    await brain.startup()
    png = _make_png(tmp / "a.png")
    await brain.handle_event(_image_event(png, group=False))
    assert vision.calls == [], "本地有字时不应调视觉模型"
    assert "【图片文字】夜露死苦" in brain.llm.calls[-1]
    await brain.shutdown()

    vision2 = FakeVision(["一张夜色图"])
    brain2, _ = _make_brain(ocr=ImageReader(client=vision2,
                                            local_engine=lambda d: "",
                                            max_chars=200))
    await brain2.startup()
    await brain2.handle_event(_image_event(png, group=False))
    assert "【图片描述】一张夜色图" in brain2.llm.calls[-1]
    await brain2.shutdown()
    print("PASS 私聊 OCR：每张识别、文字/描述两种标记注入决策正文")


async def t_brain_group_gate():
    # 群聊门控：ocr_group_chance=0 不识别；=1 识别
    calls = []

    def engine(data):
        calls.append(data)
        return "群里的字"

    brain, tmp = _make_brain(ocr=ImageReader(local_engine=engine, max_chars=200),
                             ocr_group_chance=0.0)
    await brain.startup()
    png = _make_png(tmp / "b.png")
    await brain.handle_event(_image_event(png, group=True))
    assert calls == [], "ocr_group_chance=0 时群聊图片不应识别"
    await brain.shutdown()

    calls2 = []

    def engine2(data):
        calls2.append(data)
        return "群里的字"

    brain2, _ = _make_brain(ocr=ImageReader(local_engine=engine2, max_chars=200),
                            ocr_group_chance=1.0)
    await brain2.startup()
    await brain2.handle_event(_image_event(png, group=True))
    assert len(calls2) == 1 and "【图片文字】群里的字" in brain2.llm.calls[-1]
    await brain2.shutdown()
    print("PASS 群聊门控：概率 0 跳过 / 概率 1 识别")


async def t_brain_ocr_off():
    # ocr_local 关闭且无视觉模型：OCR 整体关闭，消息照常处理（[图片] 占位）
    brain, tmp = _make_brain(vision=None, ocr_local=False)
    await brain.startup()
    png = _make_png(tmp / "c.png")
    await brain.handle_event(_image_event(png, group=False))
    assert "[图片]" in brain.llm.calls[-1]
    assert "【图片文字】" not in brain.llm.calls[-1]
    await brain.shutdown()
    print("PASS OCR 关闭（本地关 + 无视觉）：消息照常")


async def t_default_group_chance_derives_from_silence():
    # ocr_group_chance 未显式配置 → 默认 = 1 - 群聊沉默因子
    brain, _ = _make_brain(ocr=ImageReader(local_engine=lambda d: "x", max_chars=200),
                           group_meta_silence=0.8)
    await brain.startup()
    assert abs(brain.ocr_group_chance - 0.2) < 1e-9
    await brain.shutdown()
    print("PASS 默认群聊识别概率 = 1 - 群聊沉默因子（0.8 → 0.2）")


async def t_real_paddle_smoke():
    # 真实 PaddleOCR 冒烟：未安装 paddleocr 或模型目录缺失则跳过
    if importlib.util.find_spec("paddleocr") is None:
        print("SKIP 真实 PaddleOCR 冒烟：未安装 paddleocr")
        return
    model_root = Path(__file__).parent.parent / "paddle_models"
    det = model_root / "det" / "ch_PP-OCRv4_det_infer" / "inference.pdmodel"
    if not det.exists():
        print("SKIP 真实 PaddleOCR 冒烟：本地模型不存在")
        return
    tmp = Path(tempfile.mkdtemp())
    img = Image.new("RGB", (640, 160), "white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 60), "HELLO 123", fill="black", font=ImageFont.load_default(24))
    png = tmp / "smoke.png"
    img.save(png)
    reader = ImageReader(client=None, local=True, model_root=model_root, max_chars=200)
    kind, text = await reader.read(str(png))
    assert kind == "文字", f"真实 PaddleOCR 应识别到文字：{(kind, text)}"
    assert "HELLO" in text.upper(), f"识别结果应含 HELLO：{text!r}"
    await reader.close()
    print(f"PASS 真实 PaddleOCR 冒烟：识别到 {text!r}")


if __name__ == "__main__":
    t_preprocess()
    t_garbled_ratio_unit()
    asyncio.run(t_reader_local_first())
    asyncio.run(t_garbled_fallback_uses_original())
    asyncio.run(t_brain_private_ocr())
    asyncio.run(t_brain_group_gate())
    asyncio.run(t_brain_ocr_off())
    asyncio.run(t_default_group_chance_derives_from_silence())
    asyncio.run(t_real_paddle_smoke())
    print("\n全部测试通过 ✅")
