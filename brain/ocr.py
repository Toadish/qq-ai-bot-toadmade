# -*- coding: utf-8 -*-
"""
ocr.py — 聊天图片文字识别（本地 PaddleOCR 优先 + 视觉 LLM 兜底）
=================================================================
成本与稳定性策略（用户拍板）：
  - **常态**：本地 PaddleOCR（免费、稳定、无 API 成本），用**原图**识别
    （本地无 token 成本，不压缩保证精度）；
  - **兜底**：只在本地"没字/乱码"时才调 VLM（OpenAI 兼容接口，llm.vision
    配置）：无字 → 图片描述（用压缩图省 token）；乱码 → 原图重试识别；
  - 不配视觉模型也能纯本地跑；PaddleOCR 未安装且无视觉模型 → OCR 关闭，
    消息流不受影响（占位符仍是 [图片]）。

本地模型：优先用 brain/paddle_models（det/rec/cls 三个 PP-OCRv4 目录，随
源码包分发，离线可用）；目录不存在时走 paddleocr 默认下载（用户目录）。
"""

import asyncio
import base64
import io
import unicodedata
from pathlib import Path

import httpx
from PIL import Image

OCR_PROMPT = (
    "请识别这张图片里的文字内容。只输出识别到的文字，保持原有分行；"
    "图片里没有文字就只输出「无文字」。不要解释、不要翻译、不要补充。"
)
DESC_PROMPT = (
    "请用一句话描述这张图片的内容（画面里有什么、是什么场景、什么风格），"
    "不超过 50 字。不要评价、不要解释。"
)

MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024   # 与收图限制一致
LONG_SIDE = 1024                        # 预处理：长边上限（像素）
JPEG_QUALITY = 72
OCR_MAX_TOKENS = 512
GARBLED_THRESHOLD = 0.5                 # 乱码/不可读字符占比超过它 → 触发兜底

_RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS


def garbled_ratio(text: str) -> float:
    """乱码/不可读字符占比（0~1）。

    按 Unicode 类别统计：替换符（U+FFFD）、控制符、代理区、私用区、
    未分配码位等 C* 类别都算不可读。正常文字（汉字/字母/标点/空白）为 0。
    """
    if not text:
        return 0.0
    bad = sum(1 for ch in text
              if ch == "\ufffd" or unicodedata.category(ch).startswith("C"))
    return bad / len(text)


class ImageReader:
    """图片 → 文字/描述。client 为视觉 LLM 兜底（可空）；local 为本地 PaddleOCR。

    参数：
      client       OpenAI 兼容客户端（brain/llm.py 的 LLMClient），None = 无兜底
      local        是否启用本地 PaddleOCR（惰性导入，首次使用时加载模型）
      local_engine 测试注入：callable(bytes) -> str，代替真实 PaddleOCR
      model_root   本地模型目录根（含 det/rec/cls 子目录），None = 用默认下载
    """

    def __init__(self, client=None, local: bool = True, local_engine=None,
                 model_root=None, max_chars: int = 200):
        self.client = client
        self.local = local
        self._local_engine = local_engine
        self._paddle = None
        self.model_root = Path(model_root) if model_root else None
        self.max_chars = max_chars

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()

    # ---------------- 本地 PaddleOCR ----------------

    def _paddle_engine(self):
        """惰性构建 PaddleOCR（不用本地 OCR 就不付导入/加载成本）。"""
        if self._paddle is None:
            from paddleocr import PaddleOCR   # noqa: PLC0415 惰性导入
            kwargs = {"use_angle_cls": False, "lang": "ch", "show_log": False}
            if self.model_root:
                det = self.model_root / "det" / "ch_PP-OCRv4_det_infer"
                rec = self.model_root / "rec" / "ch_PP-OCRv4_rec_infer"
                cls = self.model_root / "cls" / "ch_ppocr_mobile_v2.0_cls_infer"
                if det.exists() and rec.exists() and cls.exists():
                    kwargs.update(
                        det_model_dir=str(det), rec_model_dir=str(rec),
                        cls_model_dir=str(cls),
                    )
            self._paddle = PaddleOCR(**kwargs)
        return self._paddle

    def _paddle_ocr_sync(self, data: bytes) -> str:
        """本地识别（CPU 推理，放在工作线程里跑，不阻塞事件循环）。"""
        import numpy as np   # noqa: PLC0415
        img = Image.open(io.BytesIO(data)).convert("RGB")
        result = self._paddle_engine().ocr(np.asarray(img), cls=False)
        lines = []
        for page in (result or []):
            for item in (page or []):
                if item and len(item) > 1 and item[1]:
                    txt = str(item[1][0] or "").strip()
                    if txt:
                        lines.append(txt)
        return "\n".join(lines)

    # ---------------- 视觉模型兜底 ----------------

    @staticmethod
    def preprocess(data: bytes) -> bytes:
        """预处理：RGB → 长边 ≤ LONG_SIDE → JPEG（视觉兜底用，省图像 token）。"""
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB")
        w, h = img.size
        scale = LONG_SIDE / max(w, h)
        if scale < 1:
            img = img.resize(
                (max(1, int(w * scale)), max(1, int(h * scale))), _RESAMPLE
            )
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=JPEG_QUALITY)
        return buf.getvalue()

    @staticmethod
    def _data_uri(data: bytes) -> str:
        """字节 → data URI（按真实格式，原图重试用原格式避免二次失真）。"""
        try:
            fmt = (Image.open(io.BytesIO(data)).format or "jpeg").lower()
        except Exception:
            fmt = "jpeg"
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:image/{fmt};base64,{b64}"

    async def _call(self, data: bytes, prompt: str):
        """一次视觉调用，返回文本（失败抛异常）。"""
        content, _usage = await self.client.chat(
            [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": self._data_uri(data)}},
                ],
            }],
            max_tokens=OCR_MAX_TOKENS,
        )
        return (content or "").strip()

    @staticmethod
    def _valid(text: str) -> bool:
        """本地/视觉识别结果是否可用：有字且不是「无文字」且不严重乱码。"""
        return bool(text) and text != "无文字" and garbled_ratio(text) <= GARBLED_THRESHOLD

    async def _fetch_bytes(self, f: str):
        """图片地址 → 字节。支持本地路径 / file:// URI / http(s) URL。"""
        if f.startswith("file://"):
            return Path(f[len("file://"):]).read_bytes()
        if f.startswith("http://") or f.startswith("https://"):
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                resp = await client.get(f)
                if resp.status_code != 200:
                    return None
                data = resp.content
                if len(data) > MAX_DOWNLOAD_BYTES:
                    return None
                return data
        return Path(f).read_bytes()

    # ---------------- 主流程 ----------------

    async def read(self, f: str):
        """识别一张图片。返回 (kind, text)：kind ∈ {"文字","描述"}；失败 (None, None)。

        常态：本地 PaddleOCR（原图）。兜底：无字 → 视觉描述（压缩图）；
        乱码 → 视觉原图重试。两者都没有 → (None, None)。
        """
        if not f:
            return None, None
        try:
            data = await self._fetch_bytes(f)
        except Exception as exc:
            print(f"[OCR] 取图失败（{str(f)[:80]}）：{exc!r}")
            return None, None
        if not data:
            print(f"[OCR] 图片取不到字节（{str(f)[:80]}）")
            return None, None
        # ---- 常态：本地 PaddleOCR（原图，保证精度）----
        local_text = ""
        if self.local:
            try:
                if self._local_engine is not None:
                    local_text = str(await asyncio.to_thread(self._local_engine, data) or "")
                else:
                    local_text = await asyncio.to_thread(self._paddle_ocr_sync, data)
                local_text = local_text.strip()
            except Exception as exc:
                print(f"[OCR] 本地识别失败（{str(f)[:80]}）：{exc!r}")
                local_text = ""
        if self._valid(local_text):
            print(f"[OCR] 本地识别到文字（{len(local_text)} 字）")
            return "文字", local_text[: self.max_chars]
        # ---- 兜底：视觉模型（没配置就到此为止）----
        if self.client is None:
            return None, None
        if local_text:
            # 本地有字但乱码 → 视觉模型用原图重试识别
            print("[OCR] 本地文字疑似乱码，改由视觉模型识别原图")
            try:
                t2 = await self._call(data, OCR_PROMPT)
            except Exception as exc:
                print(f"[OCR] 视觉原图重试失败：{exc!r}")
                t2 = ""
            if self._valid(t2):
                print(f"[OCR] 视觉重试成功（{len(t2)} 字）")
                return "文字", t2[: self.max_chars]
            processed = self.preprocess(data)
        else:
            # 本地无字 → 视觉描述（压缩图省 token）
            print("[OCR] 本地未识别到文字，转视觉模型描述")
            processed = self.preprocess(data)
        try:
            desc = await self._call(processed, DESC_PROMPT)
        except Exception as exc:
            print(f"[OCR] 视觉兜底失败：{exc!r}")
            return None, None
        desc = (desc or "").strip()
        if not desc or desc == "无文字":
            return None, None
        print(f"[OCR] 视觉描述（{len(desc)} 字）")
        return "描述", desc[: self.max_chars]
