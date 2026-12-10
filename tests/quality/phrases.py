"""Annotations and searches written for the search by meaning: text only, no picture.

The annotations are invented, in the caption model's manner (a paragraph: what
it shows, then the details and the background), and the searches are what a
person would type. Each names the annotations that answer it; a search with no
answer measures what is shown when the library has nothing of the kind.
Written before any model saw it. scripts/phrase_quality.py measures with it.
"""
from __future__ import annotations

from dataclasses import dataclass

PHRASE = "phrase"      # a few words in Portuguese or Spanish against the English annotation
ENGLISH = "english"    # the same in English, in other words than the annotation's
WORD = "word"          # a single word, a synonym or a translation
NOTHING = "nothing"    # nothing in the library answers it

ANNOTATIONS: dict[str, str] = {
    "dog_beach": "The image shows a brown dog standing on a sandy beach. The dog is looking towards the camera with its tongue out. In the background, there are waves and a clear blue sky.",
    "cat_desk": "The image shows a gray cat sitting on top of a wooden desk. Next to the cat there is a laptop and a cup. The cat appears to be looking at the screen.",
    "sunset": "The image shows a beautiful sunset over the ocean. The sky is filled with orange and pink clouds. The sun is reflected on the surface of the water.",
    "smiley": "The image is a yellow smiley face with a black outline. The face has two small black eyes and a wide smile. The background is plain white.",
    "birthday": "The image shows a group of people gathered around a table with a birthday cake. The cake has several lit candles on top. Everyone appears to be clapping and there are balloons on the wall.",
    "soccer": "The image shows a group of men playing soccer on a grass field. One of the players is kicking the ball towards the goal. There are spectators in the stands.",
    "car_red": "The image shows a red sports car parked on the side of a street. The car has black wheels and tinted windows. There are buildings and trees in the background.",
    "baby": "The image shows a baby sleeping in a white crib. The baby is wearing a striped onesie and is covered with a soft blanket. There is a stuffed bear next to the baby.",
    "pizza": "The image shows a large pizza on a wooden board. The pizza is topped with melted cheese, tomatoes and basil leaves. There is a glass of soda next to it.",
    "mountain_snow": "The image shows a mountain range covered in snow. There are pine trees in the foreground. The sky is overcast and the scene looks cold.",
    "chat": "The image is a screenshot of a conversation on a messaging app. The messages are shown in white and green bubbles. The name of the contact is at the top of the screen.",
    "receipt": "The image is a photo of a printed receipt from a store. The receipt lists several items with their prices. The total amount is shown at the bottom.",
    "wedding": "The image shows a bride and groom standing in front of an altar. The bride is wearing a long white dress and holding a bouquet of roses. Guests are seated on both sides of the aisle.",
    "bike": "The image shows a young man riding a bicycle on a paved road. He is wearing a helmet and a backpack. There are cars parked along the street.",
    "rain_window": "The image shows raindrops on a glass window. Through the window, the lights of a city can be seen at night. The overall mood is calm and melancholic.",
    "crying": "The image is a cartoon drawing of a young girl crying. She has big blue eyes with tears running down her cheeks. The background is dark purple.",
    "angry_man": "The image shows a man in a suit shouting at a computer. His face is red and his fists are clenched. Papers are scattered over the table.",
    "hospital": "The image shows an elderly woman lying in a hospital bed. A nurse in blue uniform is standing next to her. There is medical equipment on the wall.",
    "guitar": "The image shows a man playing an acoustic guitar on a stage. He is sitting on a stool in front of a microphone. The stage is lit with blue lights.",
    "plane": "The image shows a commercial airplane taking off from a runway. The airplane is white with a blue tail. The sky is partly cloudy.",
    "flowers": "The image shows a vase with sunflowers on a windowsill. Sunlight is coming through the window. The vase is made of clear glass.",
    "chart": "The image is a bar chart showing sales over five months. The bars are blue and have different heights. The horizontal axis is labeled with the names of the months.",
    "house": "The image is a drawing of a small house with a red roof. There is a green lawn in front of the house and a brown door. The sky is light blue.",
    "horse": "The image shows a woman riding a black horse through an open field. She is wearing boots and a hat. The grass is tall and dry.",
    "gym": "The image shows a muscular man lifting a heavy barbell in a gym. He is wearing a black tank top. There are mirrors and weights behind him.",
    "books": "The image shows a tall bookshelf filled with old books. The books have leather covers in different colors. A ladder is leaning against the shelf.",
    "fire": "The image shows a campfire burning at night. A few people are sitting on logs around the fire. Sparks are flying into the dark sky.",
    "bird": "The image shows a small colorful parrot perched on a branch. The bird has green feathers and a yellow beak. The background is blurred.",
    "robot": "The image is a digital illustration of a large robot standing in a ruined city. The robot has glowing red eyes. There is smoke rising from the buildings.",
    "couple_kiss": "The image shows a young couple kissing under an umbrella. They are standing on a wet sidewalk. The street is empty behind them.",
    "kids_pool": "The image shows three children jumping into a swimming pool. They are wearing colorful swimsuits. Water is splashing everywhere.",
    "math": "The image is a photo of a notebook page with handwritten equations. The text is written in blue ink. Some of the numbers are underlined.",
    "christmas": "The image shows a decorated Christmas tree in a living room. There are wrapped gifts under the tree. Colorful lights are hanging on the branches.",
    "map": "The image is a map of a subway system with lines in different colors. Each station is marked with a small white circle. There is a legend in the corner.",
    "motorcycle": "The image shows a motorcycle lying on its side on a road after an accident. There are pieces of plastic on the ground. A police officer is standing nearby.",
    "selfie_mirror": "The image shows a young woman taking a picture of herself in a bathroom mirror. She is holding a phone in her right hand. She has long dark hair.",
    "truck": "The image shows a large truck loaded with wooden logs on a highway. The truck is blue. There are hills in the distance.",
    "fish": "The image shows an old man holding a big fish on a small boat. He is smiling at the camera. The lake behind him is calm.",
    "dancing": "The image shows people dancing at a crowded party. There are colorful lights and smoke in the room. Some of them are raising their arms.",
    "puppy_sleep": "The image shows a small puppy asleep on a red couch. The puppy is curled up next to a cushion. The room is dimly lit.",
}

# (search, the annotations that answer it, kind)
SEARCHES: list[tuple[str, tuple[str, ...], str]] = [
    ("cachorro na praia", ("dog_beach",), PHRASE),
    ("gato em cima da mesa", ("cat_desk",), PHRASE),
    ("pôr do sol no mar", ("sunset",), PHRASE),
    ("carinha sorrindo", ("smiley",), PHRASE),
    ("festa de aniversário", ("birthday",), PHRASE),
    ("jogo de futebol", ("soccer",), PHRASE),
    ("carro vermelho", ("car_red",), PHRASE),
    ("nenê dormindo no berço", ("baby",), PHRASE),
    ("montanha com neve", ("mountain_snow",), PHRASE),
    ("print de conversa", ("chat",), PHRASE),
    ("nota fiscal de compra", ("receipt",), PHRASE),
    ("noivos na igreja", ("wedding",), PHRASE),
    ("rapaz andando de bicicleta", ("bike",), PHRASE),
    ("chuva na janela", ("rain_window",), PHRASE),
    ("menina chorando", ("crying",), PHRASE),
    ("homem bravo gritando", ("angry_man",), PHRASE),
    ("senhora internada", ("hospital",), PHRASE),
    ("tocando violão", ("guitar",), PHRASE),
    ("avião decolando", ("plane",), PHRASE),
    ("gráfico de vendas", ("chart",), PHRASE),
    ("mulher andando a cavalo", ("horse",), PHRASE),
    ("cara forte malhando", ("gym",), PHRASE),
    ("casal se beijando na chuva", ("couple_kiss",), PHRASE),
    ("crianças na piscina", ("kids_pool",), PHRASE),
    ("lição de matemática", ("math",), PHRASE),
    ("acidente de moto", ("motorcycle",), PHRASE),
    ("foto no espelho", ("selfie_mirror",), PHRASE),
    ("pescador com peixe", ("fish",), PHRASE),
    ("galera dançando na balada", ("dancing",), PHRASE),
    ("filhote dormindo no sofá", ("puppy_sleep",), PHRASE),
    ("árbol de navidad", ("christmas",), PHRASE),
    ("mapa del metro", ("map",), PHRASE),
    ("estante con libros", ("books",), PHRASE),
    ("fogata por la noche", ("fire",), PHRASE),
    ("a happy face", ("smiley",), ENGLISH),
    ("sun going down at sea", ("sunset",), ENGLISH),
    ("infant taking a nap", ("baby",), ENGLISH),
    ("kitten near a computer", ("cat_desk",), ENGLISH),
    ("people getting married", ("wedding",), ENGLISH),
    ("jet leaving the airport", ("plane",), ENGLISH),
    ("weightlifting", ("gym",), ENGLISH),
    ("homework with numbers", ("math",), ENGLISH),
    ("giant mech", ("robot",), ENGLISH),
    ("football match", ("soccer",), ENGLISH),
    ("mar", ("sunset", "dog_beach"), WORD),
    ("oceano", ("sunset", "dog_beach"), WORD),
    ("cachorro", ("dog_beach", "puppy_sleep"), WORD),
    ("gatinho", ("cat_desk",), WORD),
    ("sorridente", ("smiley", "fish"), WORD),
    ("casamento", ("wedding",), WORD),
    ("futebol", ("soccer",), WORD),
    ("bebê", ("baby",), WORD),
    ("pássaro", ("bird",), WORD),
    ("avião", ("plane",), WORD),
    ("caminhão", ("truck",), WORD),
    ("flores", ("flowers", "wedding"), WORD),
    ("natal", ("christmas",), WORD),
    ("livros", ("books",), WORD),
    ("fogueira", ("fire",), WORD),
    ("triste", ("crying", "rain_window"), WORD),
    ("automóvel", ("car_red",), WORD),
    ("moradia", ("house",), WORD),
    ("submarino nuclear", (), NOTHING),
    ("girafa comendo folhas", (), NOTHING),
    ("receita de bolo de cenoura", (), NOTHING),
    ("jogador de basquete", (), NOTHING),
    ("foguete na lua", (), NOTHING),
    ("dentista", (), NOTHING),
    ("partida de xadrez", (), NOTHING),
    ("tartaruga", (), NOTHING),
    ("passaporte", (), NOTHING),
    ("elephant in the savanna", (), NOTHING),
    ("a violin concert", (), NOTHING),
    ("tornado", (), NOTHING),
    ("boleto do condomínio", (), NOTHING),
    ("neurônios no microscópio", (), NOTHING),
    ("pirâmides do egito", (), NOTHING),
    ("queijo e vinho", (), NOTHING),
]


@dataclass(frozen=True)
class Search:
    text: str
    expected: tuple[str, ...]
    kind: str


def searches() -> list[Search]:
    return [Search(*row) for row in SEARCHES]
