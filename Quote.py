from Hyper import Segments
from Hyper.Events import gen_message
from PIL import Image, ImageDraw, ImageFont
import os
import uuid
import asyncio
import urllib.parse
from io import BytesIO
from pathlib import Path
import httpx
import emoji as emoji_lib

# 基于源码目录，避免从非项目 cwd 启动时找不到 assets/temps
_QUOTE_ROOT = Path(__file__).resolve().parent
TEMP_DIR = str(_QUOTE_ROOT / "temps")
ASSETS_DIR = _QUOTE_ROOT / "assets"
SPECIAL_MASK_UIDS = {1348472639}


def _validate_image_url(url: str) -> tuple[str, str, str, str]:
    """校验图片 URL 并返回 (原始逻辑 URL, 固定到已校验 IP 的请求 URL, Host 头, SNI 主机名)。

    先把主机名解析成 IP 并校验全部解析结果均非内网/回环，再直接把连接地址固定到
    已校验的字面 IP，避免 HTTPX 二次 DNS 解析产生 DNS 重绑定（TOCTOU）窗口。
    """
    allowed_schemes = {"http", "https"}
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        raise ValueError("无效的图片 URL")
    if parsed.scheme not in allowed_schemes:
        raise ValueError("仅支持 http/https 图片链接")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("无效的图片 URL")
    if host.lower() in {"localhost", "ip6-localhost", "ip6-loopback"}:
        raise ValueError("禁止访问本地地址")
    if parsed.username or parsed.password:
        raise ValueError("禁止带认证信息的图片 URL")
    # 主机名要先解析成 IP 再判断：只对字面量 IP 做检查的话，
    # 一个解析到 127.0.0.1 的域名照样能过。所有解析结果都必须干净。
    import ipaddress
    import socket
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        raise ValueError(f"主机名无法解析：{e}")
    if not infos:
        raise ValueError("主机名无法解析")
    pinned_ip = ""
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            raise ValueError("禁止访问无法识别的地址")
        mapped = getattr(addr, "ipv4_mapped", None)
        if mapped is not None:
            addr = mapped
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            raise ValueError(f"禁止访问内网地址（{ip}）")
        if not pinned_ip:
            pinned_ip = str(addr)

    host_lit = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{host_lit}:{parsed.port}" if parsed.port else host_lit
    pinned_url = urllib.parse.urlunparse((
        parsed.scheme,
        pinned_netloc,
        parsed.path or "/",
        parsed.params,
        parsed.query,
        "",
    ))
    sni_host = host.encode("idna").decode("ascii")
    return url, pinned_url, parsed.netloc, sni_host


async def fetch_image_bytes(url: str, max_redirects: int = 5) -> bytes:
    current_url, pinned_url, host_header, sni_host = _validate_image_url(url)
    max_bytes = 8 * 1024 * 1024
    # 禁止自动跟随重定向：否则外网 URL 返回 302 指向 127.0.0.1/内网 IP 可绕过 SSRF 检查。
    # 手动逐跳校验目标地址并固定解析出的 IP 后再请求，同时用 stream 限制内存占用。
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        for _ in range(max_redirects + 1):
            req_kwargs = {"headers": {"Host": host_header}}
            if current_url.lower().startswith("https://"):
                req_kwargs["extensions"] = {"sni_hostname": sni_host}
            async with client.stream("GET", pinned_url, **req_kwargs) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError("图片链接重定向缺少目标地址")
                    next_url = urllib.parse.urljoin(current_url, location)
                    current_url, pinned_url, host_header, sni_host = _validate_image_url(next_url)
                    continue
                resp.raise_for_status()
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise ValueError("图片过大（超过 8MB）")
                chunks = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("图片过大（超过 8MB）")
                    chunks.append(chunk)
                return b"".join(chunks)
    raise ValueError("图片链接重定向次数过多")


async def open_image_from_url(url: str) -> Image.Image:
    data = await fetch_image_bytes(url)
    return Image.open(BytesIO(data))


def square_scale(image: Image.Image, height: int) -> Image.Image:
    old_width, old_height = image.size
    if old_height <= 0:
        return image
    ratio = height / old_height
    width = max(1, int(old_width * ratio))
    return image.resize((width, height))


def _is_emoji_char(char: str) -> bool:
    if not char:
        return False
    if char in emoji_lib.EMOJI_DATA:
        return True
    code = ord(char)
    emoji_ranges = (
        (0x1F300, 0x1F5FF),
        (0x1F600, 0x1F64F),
        (0x1F680, 0x1F6FF),
        (0x1F700, 0x1F77F),
        (0x1F900, 0x1F9FF),
        (0x1FA70, 0x1FAFF),
        (0x2600, 0x26FF),
        (0x2700, 0x27BF),
    )
    return any(lo <= code <= hi for lo, hi in emoji_ranges)


def _select_font(char, fonts):
    if char.isdigit() or char == '.':
        return fonts["digit"], (255, 0, 0)
    if _is_emoji_char(char):
        return fonts["emoji"], (255, 255, 255)
    return fonts["title"], (255, 255, 255)


def _render_to_file(quote, head_img, name, uin, out_path):
    mask_name = "maskrbc.png" if uin in SPECIAL_MASK_UIDS else "mask.png"
    mask_path = ASSETS_DIR / "quote" / mask_name

    mask = Image.open(mask_path).convert("RGBA")
    background = Image.new('RGBA', mask.size, (255, 255, 255, 255))
    head = head_img.convert("RGBA")

    fonts = {
        "title": ImageFont.truetype(str(ASSETS_DIR / "t.ttf"), size=36),
        "desc": ImageFont.truetype(str(ASSETS_DIR / "n.ttf"), size=30),
        "digit": ImageFont.truetype(str(ASSETS_DIR / "sz.ttf"), size=36),
        "emoji": ImageFont.truetype(str(ASSETS_DIR / "e.ttf"), size=36),
    }

    background.paste(square_scale(head, 640), (0, 0))
    background.paste(mask, (0, 0), mask)

    draw = ImageDraw.Draw(background)

    text_left = 640
    text_right = mask.size[0] - 20
    available_width = max(100, text_right - text_left)

    x_offset = text_left
    y_offset = 165
    line_height = 40
    max_text_y = 435  # 底部签名在 y=465，避免长正文重叠签名

    normalized_quote = str(quote or "").replace("\r\n", "\n").replace("\r", "\n")
    for idx, char in enumerate(normalized_quote):
        if char == "\n":
            x_offset = text_left
            y_offset += line_height
            if y_offset > max_text_y:
                break
            continue

        font, fill_color = _select_font(char, fonts)
        try:
            char_width = font.getlength(char)
        except Exception:
            char_width = font.size

        if x_offset + char_width > text_left + available_width:
            x_offset = text_left
            y_offset += line_height
            if y_offset > max_text_y:
                draw.text((text_left + available_width - 36, y_offset - line_height), "…",
                          font=fonts["title"], fill=(255, 255, 255))
                break

        draw.text((x_offset, y_offset), char, font=font, fill=fill_color)
        x_offset += char_width

    name_x = 862 if len(name) >= 7 else 1000
    draw.text((name_x, 465), f"——{name}", font=fonts["desc"], fill=(112, 112, 112))

    nbg = Image.new('RGB', mask.size, (0, 0, 0))
    nbg.paste(background, (0, 0))
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    nbg.save(out_path)


async def get_image(quote, ava_url, name, uin, out_path):
    head_img = await open_image_from_url(ava_url)
    await asyncio.to_thread(_render_to_file, quote, head_img, name, uin, out_path)


async def handle(message, actions, images=None, msg_content=None):
    if not message or not isinstance(message[0], Segments.Reply):
        return None

    content = msg_content if msg_content is not None else await actions.get_msg(message[0].id)
    data = getattr(content, "data", None)
    if not isinstance(data, dict) or not isinstance(data.get("sender"), dict):
        raise ValueError("未能获取被引用消息的发送者信息")
    sender = data["sender"]
    name = sender.get("card") or sender.get("nickname") or str(sender.get("user_id", ""))
    uin = sender.get("user_id", 0)

    raw_message = data.get("message", "")
    message_obj = gen_message({"message": raw_message})
    text = str(message_obj).replace("[图片]", "")

    ava_url = images if images else f"http://q2.qlogo.cn/headimg_dl?dst_uin={uin}&spec=640"

    out_path = os.path.join(TEMP_DIR, f"quote_{uuid.uuid4().hex}.png")
    await get_image(text, ava_url, name, uin, out_path)

    return Segments.Image(Path(out_path).resolve().as_uri())
