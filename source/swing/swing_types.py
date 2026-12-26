"""What a swing chain can be. The native library has the vanilla physics values for every kind."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class SwingType:
    label: str
    icon: str
    description: str
    # Chain or bone names matching this pattern are detected as this type.
    pattern: str
    # Name of the kind in the native library; None keeps the physics values.
    kind: str | None


SWING_TYPES = {
    'SKIRT': SwingType(
        'Skirt / Dress', 'MOD_CLOTH', 'Panels hanging around the hips, like Peach, Zelda and Rosalina. Medium weight: falls fast and settles quickly',
        r'skirt|dress|loincloth|kilt', 'Skirt'),
    'CAPE': SwingType(
        'Cape / Mantle', 'MATCLOTH', 'Long cloth from the shoulders, like Marth, Ganondorf and Meta Knight. Heavy: slow, flows out behind',
        r'mantle|cape|cloak', 'Cape'),
    'COAT': SwingType(
        'Coat / Vest Tails', 'MOD_CLOTH', 'Coat or vest flaps below the waist, like Dr. Mario and Robin. Heavy: stays close to the body',
        r'coat|vest|jacket|robe', 'Coat'),
    'SHIRTTAIL': SwingType(
        'Shirttail / Apron', 'MOD_CLOTH', 'Short flaps or aprons at the hips, like Link, Ike and Simon. Light: flaps freely',
        r'shirttail|apron|tunic|flap', 'Flap'),
    'HAIR': SwingType(
        'Hair', 'OUTLINER_DATA_CURVES', 'Bangs, ponytails and long hair, like Zelda, Palutena and Pyra. Floaty: drifts and bounces',
        r'hair|pias|ponytail|braid|bang|lock|tress', 'Hair'),
    'TAIL': SwingType(
        'Tail', 'FORCE_CURVE', 'Stiff tails that hold their shape (vanilla data: Mythra). Weightless and stiff: barely droops',
        r'tail', 'Tail'),
    'SCARF': SwingType(
        'Scarf / Ribbon', 'CURVE_PATH', 'Scarves, bandannas, headbands, ribbons and ties, like Snake and Pit. Floaty: trails and catches wind',
        r'scarf|bandanna|bandana|headband|ribbon|necktie|knot|sash', 'Scarf'),
    'SLEEVE': SwingType(
        'Sleeve', 'MOD_CLOTH', 'Loose sleeves and cuffs, like Link and Rosalina. Floaty but stiff: barely moves',
        r'sleeve|cuff', 'Sleeve'),
    'COLLAR': SwingType(
        'Collar / Hood', 'MOD_CLOTH', 'Stiff collars and hoods, like Cloud and Meta Knight. Light and stiff: barely moves',
        r'collar|hood', 'Collar'),
    'HAT': SwingType(
        'Hat', 'MOD_CLOTH', 'Floppy hats, like Link and Toon Link. Light and floaty: flops around',
        r'hat', 'Hat'),
    'WING': SwingType(
        'Wing', 'MOD_PARTICLES', 'Feathers and wing tips, like Pit and Sephiroth. Floaty and stiff: holds its spread',
        r'wing|feather', 'Wing'),
    'ACCESSORY': SwingType(
        'Accessory', 'LINKED', 'Belts, straps, strings, chains and charms, like Cloud and Sora. Heavy: dangles and swings freely',
        r'belt|strap|string|necklace|chain|keychain|stethoscope|scabbard|hilt|bag|himo|pants|tassel|earring|charm', 'Belt'),
    'JIGGLE': SwingType(
        'Jiggle', 'MOD_SOFT', 'Single soft bones that wobble in place (bust, slime, flames). Bouncy: wobbles and springs back',
        r'bust|breast|belly|slime|fire|jiggle|soft', 'Jiggle'),
    'CUSTOM': SwingType(
        'Custom (Collisions Only)', 'TOOL_SETTINGS', 'Keep the physics values you have; only fix collisions',
        r'(?!)', None),
    'EAR': SwingType(
        'Ear / Antenna', 'MOD_SOFT', 'Long ears and antennas, like Pikachu and Mewtwo. Stiff: bounces and returns',
        r'ear|mimi|antenna', 'Ear'),
    'OTHER': SwingType(
        'Other', 'QUESTION', 'Anything else. Starts from the vanilla chains with the most similar shape',
        r'(?!)', 'Other'),
}

# Detection order matters: "shirttail" must win over "tail", "cape" over "hat".
DETECT_ORDER = ('SHIRTTAIL', 'SKIRT', 'CAPE', 'COAT', 'SLEEVE', 'COLLAR', 'HAIR', 'SCARF', 'TAIL', 'WING',
                'HAT', 'ACCESSORY', 'JIGGLE', 'EAR')
# Fallback by the bone the chain hangs from, when the name says nothing.
PARENT_HINTS = (
    (('head', 'neck'), 'HAIR'),
    (('hip', 'waist', 'pelvis'), 'SKIRT'),
    (('bust', 'clavicle', 'spine', 'chest'), 'CAPE'),
    (('shoulder', 'arm', 'hand', 'wrist'), 'SLEEVE'),
    (('leg', 'knee', 'foot'), 'ACCESSORY'),
)


def type_items():
    return [(key, kind.label, kind.description, kind.icon, number) for number, (key, kind) in enumerate(SWING_TYPES.items())]


def _name_words(name):
    """Lower-case words of a bone or chain name, whole and split at capitals:
    "S_HeadBand1" -> "s headband s head band", so both "headband" and "head" are word starts."""
    spaced = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name)
    return ' '.join(re.sub(r'[^a-z]+', ' ', text.lower()).strip() for text in (name, spaced))


def detect_type(chain_name, start_bone_name, parent_name):
    # Keywords match at the start of a word, so "hat" finds "S_Hat1" but not "Chat", "lock" not "Block".
    text = f' {_name_words(chain_name)} {_name_words(start_bone_name)}'
    for key in DETECT_ORDER:
        if re.search(rf' (?:{SWING_TYPES[key].pattern})', text):
            return key
    # Run-together names like "backhair" still match inside a word; 3-letter keywords would misfire there.
    for key in DETECT_ORDER:
        if any(len(word) > 3 and word in text for word in SWING_TYPES[key].pattern.split('|')):
            return key
    parent = (parent_name or '').lower()
    for words, key in PARENT_HINTS:
        if any(word in parent for word in words):
            return key
    return 'OTHER'
