"""Small bundled character catalogue and bounded, dependency-free sprite loading."""
import math
from pathlib import Path
import stat
import struct


ASSETS = Path(__file__).resolve().parents[2] / 'apps' / 'teams-assistant' / 'assets'
POSES = ('idle', 'relax', 'poke')
MAX_SIDE = 2048
MAX_BYTES = 8 * 1024 * 1024
CHARACTERS = {
    '3d': {'name': 'Kai', 'description': 'Your developer companion',
           'files': ('chibi-3d-idle.png', 'chibi-3d-relax.png', 'chibi-3d-poke.png')},
    'nova': {'name': 'Nova', 'description': 'A curious little fox', 'sheet': 'chibi-nova-sheet.png',
             'regions': ((0,0,512,1024),(512,0,523,1024),(1035,0,501,1024))},
    'mochi': {'name': 'Mochi', 'description': 'A cheerful little robot', 'sheet': 'chibi-mochi-sheet.png'},
    'classic': {'name': 'Kai — Classic', 'description': 'The original companion', 'files': ('chibi.png',) * 3},
}
STYLES = {code: item['name'] for code, item in CHARACTERS.items()}


def character_code(value, *, strict=False):
    if isinstance(value, str) and value in CHARACTERS:
        return value
    if strict:
        raise ValueError('Choose one of the listed chibi characters.')
    return '3d'


def validate_region(region, width, height):
    if (not isinstance(region, (tuple, list)) or len(region) != 4
            or any(type(value) is not int for value in region)):
        raise ValueError('Invalid character sprite region.')
    x, y, rw, rh = region
    if (type(width) is not int or type(height) is not int or not 1 <= width <= MAX_SIDE
            or not 1 <= height <= MAX_SIDE or x < 0 or y < 0 or rw < 1 or rh < 1
            or x + rw > width or y + rh > height):
        raise ValueError('Character sprite region is outside the source image.')
    return x, y, rw, rh


def pose_source(code, pose):
    item = CHARACTERS[character_code(code, strict=True)]
    if pose not in POSES:
        raise ValueError('Choose a listed character pose.')
    filename = item.get('sheet') or item['files'][POSES.index(pose)]
    path = ASSETS / filename
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
            or getattr(info, 'st_file_attributes', 0) & 0x400 or info.st_size > MAX_BYTES):
        raise ValueError('Character asset must be a bounded bundled PNG.')
    with path.open('rb') as stream:
        header = stream.read(24)
    if len(header) != 24 or header[:8] != b'\x89PNG\r\n\x1a\n' or header[12:16] != b'IHDR':
        raise ValueError('Character asset is not a PNG.')
    width, height = struct.unpack('>II', header[16:24])
    validate_region((0, 0, width, height), width, height)
    region = None
    if item.get('sheet'):
        if item.get('regions') is not None:
            regions = item['regions']
            if not isinstance(regions,(tuple,list)) or len(regions)!=len(POSES):
                raise ValueError('Character sheet must define every pose region.')
            region = validate_region(regions[POSES.index(pose)],width,height)
        else:
            if width % 3:
                raise ValueError('Character sheet must have three equal pose columns.')
            region = validate_region((POSES.index(pose) * (width // 3), 0, width // 3, height), width, height)
    return path, region, (width, height)


def load_pose(tk, code, pose, maximum, *, originals=None):
    if isinstance(maximum, bool) or not isinstance(maximum, (int, float)) or not math.isfinite(maximum) or not 1 <= maximum <= MAX_SIDE:
        raise ValueError('Invalid character display size.')
    path, region, dimensions = pose_source(code, pose)
    originals = {} if originals is None else originals
    if path not in originals:
        original = tk.PhotoImage(file=str(path))
        if (original.width(), original.height()) != dimensions:
            raise ValueError('Character image dimensions changed while loading.')
        originals[path] = original
    original = originals[path]
    width, height = dimensions if region is None else region[2:]
    step = max(1, math.ceil(max(width, height) / maximum))
    if region is None:
        image = original.subsample(step)
    else:
        x, y, width, height = region
        image = tk.PhotoImage()
        image.tk.call(str(image), 'copy', str(original), '-from', x, y, x + width, y + height,
                      '-subsample', step, step)
    asset = (path, image.width(), image.height())
    if region is not None:
        asset += (region,)
    return image, asset


def character_picker(parent, tk, ttk, variable, *, on_select=None):
    """Four keyboard-accessible cards; previews are owned by this one panel."""
    images = []
    for index, (code, item) in enumerate(CHARACTERS.items()):
        card = ttk.Frame(parent, padding=8)
        card.grid(row=index // 2, column=index % 2, sticky='nsew', padx=3, pady=3)
        parent.columnconfigure(index % 2, weight=1)
        try:
            photo, _ = load_pose(tk, code, 'idle', 94)
            images.append(photo)
            preview = ttk.Label(card, image=photo, anchor='center')
            preview.pack(fill='x')
            def choose(event=None, selected=code):
                variable.set(selected)
                if on_select is not None: on_select()
            preview.bind('<Button-1>', choose)
        except (OSError, ValueError, tk.TclError):
            ttk.Label(card, text='Preview unavailable', anchor='center').pack(fill='x')
        ttk.Radiobutton(card, text=item['name'], variable=variable, value=code,
                        command=on_select).pack(anchor='w')
        ttk.Label(card, text=item['description'], wraplength=210).pack(anchor='w')
    return images
