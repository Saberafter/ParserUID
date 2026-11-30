"""低内存流式图片转 PDF 工具（零额外依赖，逐页编码落盘）。"""

from __future__ import annotations

import io
from pathlib import Path
from typing import BinaryIO
from collections.abc import Iterable

from PIL import Image, ImageOps

from .exceptions import ParseException

_PDF_HEADER = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
_DEFAULT_JPEG_QUALITY = 85


def _encode_page_jpeg(source: Path | BinaryIO, *, quality: int) -> tuple[int, int, bytes]:
    """将单张图片规范化为 RGB 并编码为基线 JPEG，用完即释放像素内存。"""
    with Image.open(source) as raw_image:
        transposed = ImageOps.exif_transpose(raw_image)
        try:
            rgb = _to_rgb(transposed)
            try:
                width, height = rgb.size
                if width <= 0 or height <= 0:
                    raise ParseException("图片尺寸异常，无法生成 PDF")
                buffer = io.BytesIO()
                try:
                    rgb.save(
                        buffer,
                        format="JPEG",
                        quality=quality,
                        optimize=True,
                        progressive=False,
                    )
                    return width, height, buffer.getvalue()
                finally:
                    buffer.close()
            finally:
                if rgb is not transposed:
                    rgb.close()
        finally:
            if transposed is not raw_image:
                transposed.close()


def _to_rgb(image: Image.Image) -> Image.Image:
    """将含透明通道或调色板的图像安全转换为白底 RGB。"""
    if image.mode == "RGB":
        return image
    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        try:
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            return background
        finally:
            rgba.close()
    return image.convert("RGB")


def stream_images_to_pdf(
    image_sources: Iterable[Path | BinaryIO],
    output_path: Path,
    *,
    jpeg_quality: int = _DEFAULT_JPEG_QUALITY,
    empty_error: str = "图片列表为空",
) -> Path:
    """逐页流式将多张图片写入标准 PDF 1.4 文件，内存占用恒定为单页大小。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_name(f"{output_path.name}.part")
    # 预留对象 1 为 Catalog，对象 2 为 Pages，页面从对象 3 起顺序追加。
    offsets: dict[int, int] = {}
    page_ids: list[int] = []
    next_obj_id = 3

    try:
        with open(temp_path, "wb") as pdf_file:
            pdf_file.write(_PDF_HEADER)

            for source in image_sources:
                width, height, jpeg_bytes = _encode_page_jpeg(source, quality=jpeg_quality)
                img_id = next_obj_id
                content_id = next_obj_id + 1
                page_id = next_obj_id + 2
                next_obj_id += 3

                # 图像 XObject（DCTDecode 原生嵌入 JPEG 字节流）
                offsets[img_id] = pdf_file.tell()
                img_header = (
                    f"{img_id} 0 obj\n"
                    f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                    f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
                    f"/Length {len(jpeg_bytes)} >>\n"
                    f"stream\n"
                ).encode("ascii")
                pdf_file.write(img_header)
                pdf_file.write(jpeg_bytes)
                pdf_file.write(b"\nendstream\nendobj\n")
                del jpeg_bytes

                # 页面绘制指令流：按原图像素尺寸 1:1 铺满画布
                content_stream = f"q {width} 0 0 {height} 0 0 cm /Im0 Do Q\n".encode("ascii")
                offsets[content_id] = pdf_file.tell()
                pdf_file.write(
                    f"{content_id} 0 obj\n<< /Length {len(content_stream)} >>\nstream\n".encode("ascii")
                )
                pdf_file.write(content_stream)
                pdf_file.write(b"endstream\nendobj\n")

                # Page 对象
                offsets[page_id] = pdf_file.tell()
                pdf_file.write(
                    (
                        f"{page_id} 0 obj\n"
                        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
                        f"/Resources << /XObject << /Im0 {img_id} 0 R >> >> "
                        f"/Contents {content_id} 0 R >>\n"
                        f"endobj\n"
                    ).encode("ascii")
                )
                page_ids.append(page_id)

            if not page_ids:
                raise ParseException(empty_error)

            # 写入 Catalog (obj 1) 与 Pages (obj 2)
            offsets[1] = pdf_file.tell()
            pdf_file.write(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")

            kids_refs = " ".join(f"{pid} 0 R" for pid in page_ids)
            offsets[2] = pdf_file.tell()
            pdf_file.write(
                f"2 0 obj\n<< /Type /Pages /Kids [{kids_refs}] /Count {len(page_ids)} >>\nendobj\n".encode("ascii")
            )

            # 写入标准 20 字节对齐 xref 交叉引用表与 trailer（18 字节主体 + " \n" = 20 字节）
            xref_offset = pdf_file.tell()
            total_objects = next_obj_id
            pdf_file.write(f"xref\n0 {total_objects}\n".encode("ascii"))
            pdf_file.write(b"0000000000 65535 f \n")
            for obj_id in range(1, total_objects):
                pdf_file.write(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))

            pdf_file.write(
                (
                    f"trailer\n<< /Size {total_objects} /Root 1 0 R >>\n"
                    f"startxref\n{xref_offset}\n%%EOF\n"
                ).encode("ascii")
            )

        temp_path.replace(output_path)
        return output_path
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
