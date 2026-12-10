"""A synthetic catalogue with a known answer for each picture, for model regressions.

Every picture is drawn here with Pillow and the DejaVu fonts kept beside this
file (free license in fonts/LICENSE; Pillow's own font has no accents), so the
same seed gives the same pixels on any machine. Each comes with what a model should
find in it: the words written on it, the keywords a caption should use, the
copies it is a duplicate of, the searches that must reach it and in which
search modes. scripts/quality_regression.py indexes it with the real models
and compares what they find with this answer and with a saved baseline.

Nothing here is a real photograph or a real person's data. Scenes and faces
that only an image generator can draw come later (a second generator).

Test tooling: it imports nothing of Iris.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import random
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

# Bump when a drawing or the answer changes: indexes and baselines of another
# version are not comparable.
GENERATOR_VERSION = 1
SIZE = (640, 480)

# Search modes, as the gallery names them (static/gallery.js).
QUICK, WRITTEN, COMPLETE, SCENE, ANNOTATIONS = "quick", "written", "hybrid", "visual", "description"
# The quick search in another language than the captions, once they are translated.
QUICK_TRANSLATED = "quick_translated"
MODEL_MODES = (COMPLETE, SCENE, ANNOTATIONS)


@dataclass
class Item:
    name: str
    kind: str
    words: list[str] = field(default_factory=list)       # written on it (OCR)
    keywords: list[str] = field(default_factory=list)    # any of these in the caption (English)
    duplicate_of: str = ""                               # the original of an altered copy


@dataclass
class Query:
    text: str
    expected: list[str]
    modes: list[str]
    category: str


@dataclass
class Manifest:
    version: int
    seed: int
    items: list[Item]
    queries: list[Query]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, text: str) -> Manifest:
        raw = json.loads(text)
        return cls(raw["version"], raw["seed"], [Item(**i) for i in raw["items"]],
                   [Query(**q) for q in raw["queries"]])


_FONTS = Path(__file__).with_name("fonts")


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_FONTS / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), size)


def _words(text: str) -> list[str]:
    return [w.strip(".,!?:;").lower() for w in text.split() if len(w.strip(".,!?:;")) >= 3]


def _centered(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, size: int,
              fill, stroke: int = 0, stroke_fill=None, bold: bool = False) -> None:
    font = _font(size, bold)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
    while right - left > box[2] - box[0] and size > 12:  # shrink to fit the width
        size -= 2
        font = _font(size, bold)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
    x = box[0] + (box[2] - box[0] - (right - left)) // 2 - left
    y = box[1] + (box[3] - box[1] - (bottom - top)) // 2 - top
    draw.text((x, y), text, font=font, fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)


def _noise_background(rng: random.Random, size=SIZE) -> Image.Image:
    base = Image.new("RGB", (size[0] // 16, size[1] // 16))
    base.putdata([tuple(rng.randrange(40, 200) for _ in range(3)) for _ in range(base.width * base.height)])
    return base.resize(size, Image.Resampling.BICUBIC).filter(ImageFilter.GaussianBlur(6))


# ── Text on images (OCR) ─────────────────────────────────────────────────────

def _plain(text: str, rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, "white")
    _centered(ImageDraw.Draw(image), (20, 20, SIZE[0] - 20, SIZE[1] - 20), text, 40, "black")
    return image


def _meme(text: str, rng: random.Random) -> Image.Image:
    image = _noise_background(rng)
    draw = ImageDraw.Draw(image)
    top, _, bottom = text.partition(" / ")
    _centered(draw, (10, 10, SIZE[0] - 10, 110), top.upper(), 40, "white", 3, "black", bold=True)
    if bottom:
        _centered(draw, (10, SIZE[1] - 110, SIZE[0] - 10, SIZE[1] - 10), bottom.upper(), 40, "white", 3, "black",
                  bold=True)
    return image


def _sign(text: str, rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, (225, 225, 220))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((60, 140, SIZE[0] - 60, SIZE[1] - 140), 24, fill=(190, 20, 30))
    _centered(draw, (70, 150, SIZE[0] - 70, SIZE[1] - 150), text.upper(), 36, "white", bold=True)
    return image


def _tilted(text: str, rng: random.Random) -> Image.Image:
    return _plain(text, rng).rotate(rng.choice((-9, -6, 6, 9)), resample=Image.Resampling.BICUBIC,
                                    fillcolor="white")


def _faint(text: str, rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, (235, 235, 235))
    _centered(ImageDraw.Draw(image), (20, 20, SIZE[0] - 20, SIZE[1] - 20), text, 30, (120, 120, 120))
    return image


_TEXTS = [  # (text, style)
    ("bom dia grupo / tenham uma ótima semana", _meme),
    ("quando o café acaba / às três da tarde", _meme),
    ("Promoção de pão francês", _plain),
    ("Aula cancelada amanhã", _plain),
    ("Vende-se bicicleta usada", _tilted),
    ("Cuidado cão bravo", _sign),
    ("Proibido estacionar", _sign),
    ("Senha do wifi convidados", _faint),
    ("Reunião adiada para quinta", _tilted),
    ("Keep calm and drink water", _plain),
    ("Out of order", _sign),
    ("Happy new year everyone", _meme),
]


# ── Documents and screenshots ────────────────────────────────────────────────

def _document(title: str, lines: list[str]) -> Callable[[random.Random], Image.Image]:
    def draw_it(rng: random.Random) -> Image.Image:
        image = Image.new("RGB", (480, 640), "white")
        draw = ImageDraw.Draw(image)
        draw.text((30, 30), title, font=_font(30, bold=True), fill="black")
        draw.line((30, 75, 450, 75), fill="black", width=2)
        for row, line in enumerate(lines):
            draw.text((30, 100 + row * 40), line, font=_font(20), fill=(30, 30, 30))
        draw.rectangle((30, 560, 450, 600), outline="black", width=2)
        for bar in range(40):  # a barcode
            if rng.random() < 0.6:
                draw.rectangle((40 + bar * 10, 566, 44 + bar * 10, 594), fill="black")
        return image
    return draw_it


def _chat(messages: list[tuple[bool, str]]) -> Callable[[random.Random], Image.Image]:
    def draw_it(rng: random.Random) -> Image.Image:
        image = Image.new("RGB", (360, 640), (236, 229, 221))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 360, 56), fill=(7, 94, 84))
        draw.ellipse((12, 10, 48, 46), fill=(200, 200, 200))
        draw.text((60, 16), "bob", font=_font(22), fill="white")
        y = 80
        for mine, text in messages:
            font = _font(20)
            width = draw.textlength(text, font=font) + 28
            left = 360 - 14 - width if mine else 14
            draw.rounded_rectangle((left, y, left + width, y + 44), 12,
                                   fill=(220, 248, 198) if mine else "white")
            draw.text((left + 14, y + 10), text, font=font, fill="black")
            y += 62
        return image
    return draw_it


# ── Drawn scenes and shapes ──────────────────────────────────────────────────

def _shape(kind: str, color: tuple[int, int, int]) -> Callable[[random.Random], Image.Image]:
    def draw_it(rng: random.Random) -> Image.Image:
        image = Image.new("RGB", SIZE, "white")
        draw = ImageDraw.Draw(image)
        cx, cy, r = SIZE[0] // 2, SIZE[1] // 2, 150
        if kind == "circle":
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
        elif kind == "square":
            draw.rectangle((cx - r, cy - r, cx + r, cy + r), fill=color)
        elif kind == "triangle":
            draw.polygon([(cx, cy - r), (cx - r, cy + r), (cx + r, cy + r)], fill=color)
        else:  # star
            points = []
            for k in range(10):
                radius = r if k % 2 == 0 else r * 0.42
                angle = -math.pi / 2 + k * math.pi / 5
                points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
            draw.polygon(points, fill=color)
        return image
    return draw_it


def _sunset(rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE)
    draw = ImageDraw.Draw(image)
    horizon = 300
    for y in range(horizon):
        t = y / horizon
        draw.line((0, y, SIZE[0], y), fill=(int(60 + 195 * t), int(40 + 110 * t), int(110 - 60 * t)))
    draw.ellipse((250, horizon - 70, 390, horizon + 70), fill=(255, 200, 60))
    for y in range(horizon, SIZE[1]):
        t = (y - horizon) / (SIZE[1] - horizon)
        draw.line((0, y, SIZE[0], y), fill=(int(30 + 20 * t), int(50 + 30 * t), int(110 + 40 * t)))
    for k in range(14):  # the sun's reflection on the water
        y = horizon + 8 + k * 12
        half = 60 - k * 3
        draw.line((320 - half, y, 320 + half, y), fill=(240, 170, 70), width=3)
    return image


def _night(rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, (10, 14, 40))
    draw = ImageDraw.Draw(image)
    for _ in range(120):
        x, y = rng.randrange(SIZE[0]), rng.randrange(SIZE[1])
        draw.point((x, y), fill=(255, 255, 230))
    draw.ellipse((420, 60, 540, 180), fill=(245, 240, 200))
    draw.ellipse((450, 50, 570, 170), fill=(10, 14, 40))  # crescent
    return image


def _bars(rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, "white")
    draw = ImageDraw.Draw(image)
    draw.line((60, 40, 60, 420), fill="black", width=3)
    draw.line((60, 420, 600, 420), fill="black", width=3)
    for k, height in enumerate((120, 260, 190, 330, 80)):
        draw.rectangle((90 + k * 100, 420 - height, 150 + k * 100, 420), fill=(40, 110, 200))
    return image


def _house(rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, (150, 210, 250))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 380, SIZE[0], SIZE[1]), fill=(90, 170, 70))
    draw.rectangle((200, 220, 440, 400), fill=(230, 200, 150))
    draw.polygon([(180, 225), (320, 110), (460, 225)], fill=(170, 50, 40))
    draw.rectangle((295, 300, 345, 400), fill=(110, 70, 40))
    draw.rectangle((225, 250, 275, 290), fill=(200, 230, 255))
    return image


def _tree(rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, (200, 230, 250))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 400, SIZE[0], SIZE[1]), fill=(110, 180, 80))
    draw.rectangle((295, 260, 345, 410), fill=(110, 70, 40))
    for dx, dy in ((0, 0), (-60, 40), (60, 40), (0, 70)):
        draw.ellipse((240 + dx, 110 + dy, 400 + dx, 270 + dy), fill=(40, 130, 50))
    return image


def _smiley(rng: random.Random) -> Image.Image:
    image = Image.new("RGB", SIZE, "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((170, 90, 470, 390), fill=(255, 215, 0), outline="black", width=4)
    draw.ellipse((250, 170, 280, 220), fill="black")
    draw.ellipse((360, 170, 390, 220), fill="black")
    draw.arc((240, 220, 400, 330), 20, 160, fill="black", width=8)
    return image


def _beach(rng: random.Random) -> Image.Image:
    """Named for a search by file name: no text on it, unlike every other picture."""
    image = Image.new("RGB", SIZE, (120, 190, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 230, SIZE[0], 330), fill=(30, 120, 190))
    draw.rectangle((0, 330, SIZE[0], SIZE[1]), fill=(235, 210, 150))
    draw.line((470, 250, 470, 400), fill=(90, 60, 40), width=6)
    draw.pieslice((380, 200, 560, 320), 180, 360, fill=(230, 60, 90))
    draw.ellipse((60, 40, 140, 120), fill=(255, 230, 90))
    return image


def _abstract(rng: random.Random) -> Image.Image:
    """A distractor: something no query is about."""
    image = _noise_background(rng)
    draw = ImageDraw.Draw(image)
    for _ in range(6):
        x, y = rng.randrange(SIZE[0]), rng.randrange(SIZE[1])
        w, h = rng.randrange(30, 160), rng.randrange(30, 160)
        draw.rectangle((x, y, x + w, y + h), outline=tuple(rng.randrange(256) for _ in range(3)), width=5)
    return image


# ── Altered copies (duplicates) ──────────────────────────────────────────────

def _as_jpeg(image: Image.Image, quality: int) -> Image.Image:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    buffer.seek(0)
    return Image.open(buffer).convert("RGB")


_ALTERATIONS: dict[str, Callable[[Image.Image], Image.Image]] = {
    "jpeg": lambda image: _as_jpeg(image, 35),
    "smaller": lambda image: image.resize((image.width * 3 // 5, image.height * 3 // 5), Image.Resampling.LANCZOS),
    "cropped": lambda image: image.crop((image.width // 25, image.height // 25,
                                         image.width - image.width // 25, image.height - image.height // 25)),
    "brighter": lambda image: ImageEnhance.Brightness(image).enhance(1.2),
}


def build(out_dir: Path, seed: int = 7) -> Manifest:
    """Draw the catalogue into ``out_dir`` and write ``manifest.json`` beside the pictures."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    items: list[Item] = []
    queries: list[Query] = []
    pictures: dict[str, Image.Image] = {}
    counter = iter(range(1, 10_000))

    def add(image: Image.Image, kind: str, *, name: str = "", **answer) -> str:
        name = name or f"IMG_{next(counter):04d}.png"
        pictures[name] = image
        items.append(Item(name=name, kind=kind, **answer))
        return name

    def ask(text: str, expected: list[str], modes: list[str], category: str) -> None:
        queries.append(Query(text, expected, modes, category))

    written = {}
    for text, style in _TEXTS:
        name = add(style(text, rng), "text",
                   words=_words(text.replace("/", " ")))
        written[text] = name
    ask("cão bravo", [written["Cuidado cão bravo"]], [QUICK, WRITTEN, COMPLETE], "ocr")
    ask("senha wifi", [written["Senha do wifi convidados"]], [QUICK, WRITTEN, COMPLETE], "ocr")
    ask("bicicleta", [written["Vende-se bicicleta usada"]], [QUICK, WRITTEN, COMPLETE], "ocr")
    ask("promocao pao", [written["Promoção de pão francês"]], [QUICK, WRITTEN], "ocr-accents")
    ask("cafe acaba", [written["quando o café acaba / às três da tarde"]], [QUICK, WRITTEN, COMPLETE], "ocr")
    ask("estacionar", [written["Proibido estacionar"]], [QUICK, WRITTEN, COMPLETE], "ocr")
    ask("reunião quinta", [written["Reunião adiada para quinta"]], [QUICK, WRITTEN, COMPLETE], "ocr-tilted")
    ask("out of order", [written["Out of order"]], [QUICK, WRITTEN, COMPLETE], "ocr")

    boleto = add(_document("BOLETO BANCÁRIO", [
        "Beneficiário: Loja Exemplo", "Vencimento: 10/01/2026", "Valor: R$ 150,00", "Pagável em qualquer banco",
    ])(rng), "document", words=["boleto", "vencimento", "valor"], keywords=["document", "receipt", "invoice", "text"])
    recibo = add(_document("RECIBO", [
        "Recebi de alice", "a quantia de R$ 80,00", "referente a aulas de violão", "Assinatura",
    ])(rng), "document", words=["recibo", "quantia", "violão"], keywords=["document", "receipt", "text"])
    ask("boleto vencimento", [boleto], [QUICK, WRITTEN, COMPLETE], "document")
    ask("recibo violão", [recibo], [QUICK, WRITTEN, COMPLETE], "document")
    ask("a printed document with text", [boleto, recibo], [SCENE, ANNOTATIONS], "document-scene")

    chat_lunch = add(_chat([(False, "vamos almoçar hoje?"), (True, "bora, meio dia"), (False, "fechado")])(rng),
                     "chat", words=["vamos", "almoçar", "hoje"], keywords=["screenshot", "chat", "message", "conversation", "phone"])
    chat_late = add(_chat([(True, "chego em dez minutos"), (False, "tá bom, te espero")])(rng),
                    "chat", words=["chego", "minutos"], keywords=["screenshot", "chat", "message", "conversation", "phone"])
    ask("almoçar hoje", [chat_lunch], [QUICK, WRITTEN, COMPLETE], "chat")
    ask("print de conversa", [chat_lunch, chat_late], [COMPLETE, ANNOTATIONS, QUICK_TRANSLATED], "chat-scene")

    shapes = {}
    for kind, color, colour_name, pt in (
        ("circle", (220, 30, 30), "red", "círculo vermelho"),
        ("square", (30, 70, 220), "blue", "quadrado azul"),
        ("triangle", (30, 160, 60), "green", "triângulo verde"),
        ("star", (250, 200, 0), "yellow", "estrela amarela"),
    ):
        shapes[kind] = add(_shape(kind, color)(rng), "shape", keywords=[kind, colour_name])
        ask(f"a {colour_name} {kind}", [shapes[kind]], [SCENE, COMPLETE, ANNOTATIONS], "shape")
        ask(pt, [shapes[kind]], [COMPLETE, QUICK_TRANSLATED], "shape-pt")

    scenes = {
        "sunset": (_sunset, ["sunset", "sunrise", "sun", "ocean", "sea", "water"],
                   ("a sunset over the sea", "pôr do sol no mar")),
        "night": (_night, ["night", "moon", "star", "sky"], ("the moon in the night sky", "lua no céu à noite")),
        "bars": (_bars, ["bar", "chart", "graph"], ("a bar chart", "gráfico de barras")),
        "house": (_house, ["house", "home", "building"], ("a drawing of a house", "desenho de uma casa")),
        "tree": (_tree, ["tree"], ("a green tree", "uma árvore")),
        "smiley": (_smiley, ["smiley", "smile", "face", "emoji", "yellow"], ("a smiley face", "carinha sorrindo")),
    }
    scene_names = {}
    for key, (draw_it, keywords, (en, pt)) in scenes.items():
        scene_names[key] = add(draw_it(rng), "scene", keywords=keywords)
        ask(en, [scene_names[key]], [SCENE, COMPLETE, ANNOTATIONS], "scene")
        ask(pt, [scene_names[key]], [COMPLETE, QUICK_TRANSLATED], "scene-pt")

    holiday = add(_beach(rng), "named", name="ferias_praia_2025.png")
    ask("ferias praia", [holiday], [QUICK, WRITTEN], "file-name")

    for _ in range(10):
        add(_abstract(rng), "distractor")

    originals = [written["Cuidado cão bravo"], written["bom dia grupo / tenham uma ótima semana"],
                 boleto, shapes["star"], scene_names["house"], chat_lunch]
    for original in originals:
        for label, alter in _ALTERATIONS.items():
            add(alter(pictures[original]), "copy", name=f"{Path(original).stem}_{label}.png",
                duplicate_of=original)

    for name, image in pictures.items():
        image.save(out_dir / name, optimize=False)
    manifest = Manifest(GENERATOR_VERSION, seed, items, queries)
    (out_dir / "manifest.json").write_text(manifest.to_json(), encoding="utf-8")
    return manifest


def fingerprint(out_dir: Path) -> str:
    """One digest of every picture and the answer: two catalogues compare by it."""
    digest = hashlib.sha256()
    for path in sorted(out_dir.iterdir()):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]
