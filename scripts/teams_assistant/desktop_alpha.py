"""Windows per-pixel character composition; no extra windows or dependencies.

The Tk canvas still owns input and layout. GDI+ scales the trusted local PNGs
once, and UpdateLayeredWindow presents their premultiplied alpha directly to the
desktop compositor rather than flattening soft edges onto a color-key matte.
"""
import ctypes as c
import math
import os
from pathlib import Path
import stat

from .win32_types import Point, Size, Rect, Blend, BitmapHeader, StartupInput
from .characters import validate_region


PARGB = 0x000E200B
LAYERED = 0x00080000
MAX_SIDE = 2048
MAX_ASSET_BYTES = 8 * 1024 * 1024


def _dimensions(width, height):
    if (type(width) is not int or type(height) is not int
            or not 1 <= width <= MAX_SIDE or not 1 <= height <= MAX_SIDE):
        raise ValueError('Character dimensions are outside the supported range.')
    return width, height


class _PixelMask:
    def __init__(self, pixels, width, height):
        self.pixels, self._width, self._height = pixels, width, height

    def width(self): return self._width
    def height(self): return self._height
    def transparency_get(self, x, y): return not self.pixels[(y*self._width+x)*4+3]
    def transparency_set(self, x, y, transparent):
        if transparent:
            index = (y*self._width+x)*4
            self.pixels[index:index+4] = b'\0\0\0\0'


def prepare_sprite_pixels(pixels, width, height, clean_photo):
    """Keep soft alpha; remove near-invisible noise without creating a matte."""
    _dimensions(width, height)
    view = memoryview(pixels).cast('B')
    if view.readonly or len(view) != width*height*4:
        raise ValueError('Invalid character pixel buffer.')
    for index in range(0, len(view), 4):
        if view[index+3] < 8:
            view[index:index+4] = b'\0\0\0\0'
    clean_photo(_PixelMask(view, width, height))


class _Native:
    """Bounded GDI/GDI+ ownership. All methods run on Tk's owning thread."""
    def __init__(self):
        self.user = c.WinDLL('user32', use_last_error=True)
        self.gdi = c.WinDLL('gdi32', use_last_error=True)
        self.plus = c.WinDLL('gdiplus', use_last_error=True)
        pointer, integer, uint, floating = c.c_void_p, c.c_int32, c.c_uint32, c.c_float
        signatures = (
            (self.user, 'GetAncestor', (pointer,uint), pointer),
            (self.user, 'IsWindow', (pointer,), integer),
            (self.user, 'GetWindowThreadProcessId', (pointer,c.POINTER(uint)), uint),
            (self.user, 'GetWindowRect', (pointer,c.POINTER(Rect)), integer),
            (self.user, 'UpdateLayeredWindow', (pointer,pointer,c.POINTER(Point),c.POINTER(Size),pointer,c.POINTER(Point),uint,c.POINTER(Blend),uint), integer),
            (self.gdi, 'CreateCompatibleDC', (pointer,), pointer),
            (self.gdi, 'DeleteDC', (pointer,), integer),
            (self.gdi, 'CreateDIBSection', (pointer,c.POINTER(BitmapHeader),uint,c.POINTER(pointer),pointer,uint), pointer),
            (self.gdi, 'SelectObject', (pointer,pointer), pointer),
            (self.gdi, 'DeleteObject', (pointer,), integer),
            (self.plus, 'GdiplusStartup', (c.POINTER(c.c_size_t),c.POINTER(StartupInput),pointer), integer),
            (self.plus, 'GdiplusShutdown', (c.c_size_t,), None),
            (self.plus, 'GdipCreateBitmapFromFile', (c.c_wchar_p,c.POINTER(pointer)), integer),
            (self.plus, 'GdipGetImageWidth', (pointer,c.POINTER(uint)), integer),
            (self.plus, 'GdipGetImageHeight', (pointer,c.POINTER(uint)), integer),
            (self.plus, 'GdipCreateBitmapFromScan0', (integer,integer,integer,integer,pointer,c.POINTER(pointer)), integer),
            (self.plus, 'GdipDisposeImage', (pointer,), integer),
            (self.plus, 'GdipGetImageGraphicsContext', (pointer,c.POINTER(pointer)), integer),
            (self.plus, 'GdipDeleteGraphics', (pointer,), integer),
            (self.plus, 'GdipSetInterpolationMode', (pointer,integer), integer),
            (self.plus, 'GdipSetPixelOffsetMode', (pointer,integer), integer),
            (self.plus, 'GdipSetCompositingMode', (pointer,integer), integer),
            (self.plus, 'GdipSetSmoothingMode', (pointer,integer), integer),
            (self.plus, 'GdipGraphicsClear', (pointer,uint), integer),
            (self.plus, 'GdipDrawImageRectI', (pointer,pointer,integer,integer,integer,integer), integer),
            (self.plus, 'GdipDrawImageRectRectI', (pointer,pointer,integer,integer,integer,integer,
                integer,integer,integer,integer,integer,pointer,pointer,pointer), integer),
            (self.plus, 'GdipCreateSolidFill', (uint,c.POINTER(pointer)), integer),
            (self.plus, 'GdipDeleteBrush', (pointer,), integer),
            (self.plus, 'GdipFillEllipse', (pointer,pointer,floating,floating,floating,floating), integer),
        )
        for library, name, arguments, result in signatures:
            function = getattr(library, name)
            function.argtypes, function.restype = arguments, result
        long_name = 'GetWindowLongPtrW' if c.sizeof(pointer) == 8 else 'GetWindowLongW'
        set_name = 'SetWindowLongPtrW' if c.sizeof(pointer) == 8 else 'SetWindowLongW'
        self.get_style = getattr(self.user, long_name)
        self.get_style.argtypes, self.get_style.restype = (pointer,integer), c.c_ssize_t
        self.set_style = getattr(self.user, set_name)
        self.set_style.argtypes, self.set_style.restype = (pointer,integer,c.c_ssize_t), c.c_ssize_t
        self.token = c.c_size_t()
        self._check(self.plus.GdiplusStartup(c.byref(self.token), c.byref(StartupInput(1,None,0,0)), None))

    @staticmethod
    def _check(status):
        if status:
            raise OSError('Native character composition failed.')

    def hwnd(self, root):
        result = self.user.GetAncestor(root.winfo_id(), 2)
        if not result: raise OSError('Character window is unavailable.')
        return result

    def style(self, hwnd): return self.get_style(hwnd, -20)

    def set_layered(self, hwnd, style):
        # SetLayeredWindowAttributes (Tk color-key mode) blocks ULW until reset.
        for value in (style & ~LAYERED, style | LAYERED):
            c.set_last_error(0)
            result = self.set_style(hwnd, -20, value)
            if not result and c.get_last_error():
                raise OSError('Character transparency could not be activated.')

    def restore(self, hwnd, style):
        # A wrapper destroyed by Tk must not turn a recycled HWND into a target.
        process = c.c_uint32()
        if (not self.user.IsWindow(hwnd)
                or not self.user.GetWindowThreadProcessId(hwnd,c.byref(process))
                or process.value != os.getpid()):
            return
        c.set_last_error(0)
        self.set_style(hwnd, -20, style)

    def sprite(self, path, width, height, clean_photo, region=None):
        metadata = path.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or path.is_symlink()
                or getattr(metadata,'st_file_attributes',0)&0x400
                or metadata.st_size > MAX_ASSET_BYTES or path.suffix.lower() != '.png'):
            raise ValueError('Character asset must be a bounded local PNG.')
        source, bitmap, graphics = c.c_void_p(), c.c_void_p(), c.c_void_p()
        pixels = c.create_string_buffer(width*height*4)
        try:
            self._check(self.plus.GdipCreateBitmapFromFile(str(path), c.byref(source)))
            source_width, source_height = c.c_uint32(), c.c_uint32()
            self._check(self.plus.GdipGetImageWidth(source, c.byref(source_width)))
            self._check(self.plus.GdipGetImageHeight(source, c.byref(source_height)))
            _dimensions(source_width.value, source_height.value)
            if region is not None:
                region = validate_region(region, source_width.value, source_height.value)
            self._check(self.plus.GdipCreateBitmapFromScan0(width,height,width*4,PARGB,pixels,c.byref(bitmap)))
            self._check(self.plus.GdipGetImageGraphicsContext(bitmap,c.byref(graphics)))
            self._check(self.plus.GdipSetCompositingMode(graphics,1))  # SourceCopy
            self._check(self.plus.GdipSetInterpolationMode(graphics,7))  # HQ bicubic
            self._check(self.plus.GdipSetPixelOffsetMode(graphics,4))  # pixel centers
            if region is None:
                self._check(self.plus.GdipDrawImageRectI(graphics,source,0,0,width,height))
            else:
                self._check(self.plus.GdipDrawImageRectRectI(graphics,source,0,0,width,height,
                    *region,2,None,None,None))  # UnitPixel; scale only this pose.
            self.plus.GdipDeleteGraphics(graphics); graphics = c.c_void_p()
            prepare_sprite_pixels(pixels,width,height,clean_photo)
            return {'bitmap':bitmap, 'pixels':pixels, 'size':(width,height)}
        except BaseException:
            if graphics:
                self.plus.GdipDeleteGraphics(graphics)
                graphics = c.c_void_p()
            if bitmap: self.plus.GdipDisposeImage(bitmap)
            raise
        finally:
            if graphics: self.plus.GdipDeleteGraphics(graphics)
            if source: self.plus.GdipDisposeImage(source)

    def dispose_sprite(self, sprite): self.plus.GdipDisposeImage(sprite['bitmap'])

    def frame(self, width, height):
        frame = {'dc':None,'dib':None,'old':None,'bitmap':c.c_void_p(),'graphics':c.c_void_p(),'size':(width,height)}
        try:
            frame['dc'] = self.gdi.CreateCompatibleDC(None)
            if not frame['dc']: raise OSError('Character drawing context unavailable.')
            header = BitmapHeader(c.sizeof(BitmapHeader),width,-height,1,32,0,width*height*4,0,0,0,0)
            pixels = c.c_void_p()
            frame['dib'] = self.gdi.CreateDIBSection(frame['dc'],c.byref(header),0,c.byref(pixels),None,0)
            if not frame['dib'] or not pixels: raise OSError('Character surface unavailable.')
            frame['old'] = self.gdi.SelectObject(frame['dc'],frame['dib'])
            if not frame['old'] or frame['old'] == c.c_void_p(-1).value:
                raise OSError('Character surface selection failed.')
            self._check(self.plus.GdipCreateBitmapFromScan0(width,height,width*4,PARGB,pixels,c.byref(frame['bitmap'])))
            self._check(self.plus.GdipGetImageGraphicsContext(frame['bitmap'],c.byref(frame['graphics'])))
            self._check(self.plus.GdipSetSmoothingMode(frame['graphics'],4))
            return frame
        except BaseException:
            self.dispose_frame(frame)
            raise

    def dispose_frame(self, frame):
        if frame.get('graphics'): self.plus.GdipDeleteGraphics(frame['graphics'])
        if frame.get('bitmap'): self.plus.GdipDisposeImage(frame['bitmap'])
        if frame.get('old') and frame.get('dc'): self.gdi.SelectObject(frame['dc'],frame['old'])
        if frame.get('dib'): self.gdi.DeleteObject(frame['dib'])
        if frame.get('dc'): self.gdi.DeleteDC(frame['dc'])

    def _ellipse(self, graphics, color, x, y, width, height):
        brush = c.c_void_p()
        self._check(self.plus.GdipCreateSolidFill(color,c.byref(brush)))
        try: self._check(self.plus.GdipFillEllipse(graphics,brush,x,y,width,height))
        finally: self.plus.GdipDeleteBrush(brush)

    def draw(self, frame, sprite, anchor, badge, busy, scale, focused, busy_anchor):
        graphics = frame['graphics']
        self._check(self.plus.GdipGraphicsClear(graphics,0))
        width,height = sprite['size']
        x,y = round(anchor[0]-width/2),round(anchor[1]-height/2)
        self._check(self.plus.GdipDrawImageRectI(graphics,sprite['bitmap'],x,y,width,height))
        if badge is not None:
            bx,by,bw,bh = badge
            border = max(1, (2 if focused else 1)*scale)
            self._ellipse(graphics,0xFFD4C2FF if focused else 0xFF8B7CAE,bx+1,by+1,bw-2,bh-2)
            self._ellipse(graphics,0xFF292B45,bx+1+border,by+1+border,bw-2-2*border,bh-2-2*border)
            dot = max(2,2*scale)
            for offset in (-5,0,5):
                self._ellipse(graphics,0xFFFFFFFF,bx+bw/2+offset*scale-dot/2,by+bh/2-dot/2,dot,dot)
        if busy:
            bx,by = busy_anchor if busy_anchor is not None else (anchor[0],anchor[1]+111*scale)
            dot,spacing = max(2,3*scale),8*scale
            for index in range(busy):
                self._ellipse(graphics,0xFF695586,bx+(index-(busy-1)/2)*spacing-dot/2,by-dot/2,dot,dot)

    def update(self, hwnd, frame):
        rect = Rect()
        if not self.user.GetWindowRect(hwnd,c.byref(rect)): raise OSError('Character window moved out of reach.')
        position,source,size,blend = Point(rect.left,rect.top),Point(0,0),Size(*frame['size']),Blend(0,0,255,1)
        return bool(self.user.UpdateLayeredWindow(hwnd,None,c.byref(position),c.byref(size),frame['dc'],c.byref(source),0,c.byref(blend),2))

    def shutdown(self):
        if self.token.value:
            self.plus.GdiplusShutdown(self.token)
            self.token = c.c_size_t()


class LayeredCharacter:
    def __init__(self, root, assets, clean_photo, *, backend=None):
        self.root, self.api = root, backend
        self.sprites, self.surface, self.window, self.original_style = {},None,None,None
        self.closed = False
        try:
            if not assets or len(assets)>4: raise ValueError('Invalid character pose set.')
            if self.api is None: self.api = _Native()
            for pose, asset in assets.items():
                if not isinstance(asset,(tuple,list)) or len(asset) not in (3,4):
                    raise ValueError('Invalid character asset description.')
                path,width,height = asset[:3]
                _dimensions(width,height)
                if len(asset)==4:
                    self.sprites[pose] = self.api.sprite(Path(path),width,height,clean_photo,asset[3])
                else:
                    self.sprites[pose] = self.api.sprite(Path(path),width,height,clean_photo)
        except BaseException:
            self.close()
            raise

    def present(self, pose, canvas_size, anchor, *, badge=None, busy=0, scale=1, focused=False, busy_anchor=None):
        if self.closed: return False
        try:
            width,height = _dimensions(*canvas_size)
            if pose not in self.sprites: pose = 'idle' if 'idle' in self.sprites else next(iter(self.sprites))
            if not 1<=scale<=2 or not math.isfinite(scale): raise ValueError('Invalid character scale.')
            if type(busy) is not int or not 0<=busy<=3: raise ValueError('Invalid character activity.')
            coordinates = (*anchor,*(badge or ()),*(busy_anchor or ()))
            if not all(isinstance(value,(int,float)) and math.isfinite(value) and abs(value)<=MAX_SIDE*4 for value in coordinates):
                raise ValueError('Invalid character placement.')
            if len(anchor)!=2 or (badge is not None and len(badge)!=4) or (busy_anchor is not None and len(busy_anchor)!=2):
                raise ValueError('Invalid character placement.')
            window = self.api.hwnd(self.root)
            if window != self.window:
                # Tk may replace its wrapper after iconify/overrideredirect.
                if self.window is not None: self.api.restore(self.window,self.original_style)
                self.window,self.original_style = window,self.api.style(window)
                self.api.set_layered(window,self.original_style)
            if self.surface is None or self.surface['size']!=(width,height):
                if self.surface is not None:
                    self.api.dispose_frame(self.surface)
                    self.surface = None
                self.surface = self.api.frame(width,height)
            self.api.draw(self.surface,self.sprites[pose],anchor,badge,busy,scale,focused,busy_anchor)
            if not self.api.update(window,self.surface):
                # Tk can reapply its color-key attributes when mapping the window.
                self.api.set_layered(window,self.original_style)
                if not self.api.update(window,self.surface): raise OSError('Character composition unavailable.')
            return True
        except (OSError,ValueError,TypeError,AttributeError,StopIteration):
            self.close()
            return False

    def close(self):
        if self.closed: return
        self.closed = True
        if self.api is not None:
            if self.surface is not None:
                self.api.dispose_frame(self.surface)
                self.surface = None
            for sprite in self.sprites.values(): self.api.dispose_sprite(sprite)
            self.sprites.clear()
            if self.window is not None: self.api.restore(self.window,self.original_style)
            self.api.shutdown()
        try:
            self.root.wm_attributes('-transparentcolor','#010101')
        except Exception:
            pass  # Tk may already be destroyed; native resources were released.


def create_layered_character(root, assets, clean_photo):
    if os.name != 'nt': return None
    try: return LayeredCharacter(root,assets,clean_photo)
    except (OSError,ValueError,TypeError,AttributeError): return None
