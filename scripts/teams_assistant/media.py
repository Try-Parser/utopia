"""Bounded current-message media retrieval; HTML links never become requests.

Only images the sender actually shared count as visual content: inline Graph hostedContents images
and image files attached to the message. Link-preview thumbnails, cards (application/vnd.microsoft.card.*),
message references, emoji and stickers are presentation, never an image to analyse.
"""
from html.parser import HTMLParser
import re

from .conversation import ImageInput, MAX_IMAGES, MAX_TOTAL_IMAGE_BYTES, validate_images
from .graph import ApiError


IMAGE_QUESTION='[Image shared]'
IMAGE_CHECK_UNAVAILABLE="I couldn't finish checking that image. Please paste the relevant text or resend it as a PNG or JPEG."
IMAGE_LOAD_NOTE='[An attached image could not be loaded. Answer the text and links; at most mention briefly that the attached image could not be loaded.]'
_HOSTED_IMAGE=re.compile(r'https://graph\.microsoft\.com/(?:v1\.0|beta)/(?:chats|teams)/[^?#\s]*/hostedContents/[^/?#\s]+/\$value\Z',re.I)
_DECORATION=re.compile(r'emoji|emoticon|sticker|animated|preview|thumbnail|card',re.I)
_IMAGE_NAME=('.png','.jpg','.jpeg','.gif','.webp')


class _Images(HTMLParser):
    """Inline images are real only when they are the message's own hostedContents (not emoji/sticker/preview)."""
    def __init__(self):
        super().__init__();self.found=False;self.decorated=0
    def handle_starttag(self,tag,attrs):
        values={key.lower():value or '' for key,value in attrs}
        decorative=bool(_DECORATION.search(values.get('itemtype','')+' '+values.get('class','')+' '+values.get('itemprop','')))
        if tag.lower()=='img':
            if not decorative and not self.decorated and _HOSTED_IMAGE.fullmatch(values.get('src','').strip()):self.found=True
        elif decorative:
            self.decorated+=1
    def handle_endtag(self,tag):
        if self.decorated and tag.lower()!='img':self.decorated-=1


def _attached_image(item):
    """A file the sender attached: an image media type or an image-named file reference, never a card or quote."""
    if not isinstance(item,dict):return False
    kind=str(item.get('contentType','')).lower()
    if kind.startswith('image/'):return True
    return kind=='reference' and str(item.get('name','')).lower().endswith(_IMAGE_NAME)


def has_visual_content(message):
    body=message.get('body',{})
    if isinstance(body,dict) and body.get('contentType')=='html':
        content=body.get('content','')
        if isinstance(content,str) and len(content)<=32768:
            parser=_Images();parser.feed(content)
            if parser.found:return True
    attachments=message.get('attachments',[])
    if isinstance(attachments,list):
        return any(_attached_image(item) for item in attachments[:20])
    return False


def load_message_images(graph,destination,message):
    """Caller has rechecked exact-message identity and participant membership."""
    if not has_visual_content(message):return (),False
    images=[];total=0;unavailable=False
    try:
        rows=graph.message_hosted_contents(destination,message['id'])
        for row in rows[:MAX_IMAGES]:
            identity=row.get('id')
            if not isinstance(identity,str) or not identity:
                unavailable=True;continue
            try:data,mime=graph.message_hosted_content(destination,message['id'],identity)
            except ApiError:
                unavailable=True;continue
            total+=len(data)
            if total>MAX_TOTAL_IMAGE_BYTES:
                unavailable=True;break
            try:images.append(ImageInput(data,mime,'image-'+str(len(images)+1)))
            except ValueError:unavailable=True
        return validate_images(images),unavailable or not bool(images)
    except (ApiError,ValueError,KeyError,TypeError,AttributeError):
        # No raw source URL, upstream exception or bytes enter status/history.
        return validate_images(images),True
