"""Executable shared image/engagement boundary, no provider or network calls."""
import base64
import hashlib
import json
from pathlib import Path
import struct
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.conversation import (ImageInput,image_geometry,image_sources,validate_images,
    engagement_action,REACTIONS,MAX_IMAGES,MAX_IMAGE_BYTES,MAX_TOTAL_IMAGE_BYTES,MAX_IMAGE_SIDE,MAX_IMAGE_PIXELS)

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=')

class ConversationTests(unittest.TestCase):
    def test_golden_engagement_and_limits(self):
        raw=(ROOT/'apps/teams-assistant/conversation.contract.json').read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),CONTRACT_HASH)
        contract=json.loads(raw)
        self.assertEqual(list(REACTIONS),contract['reactions'])
        self.assertEqual(dict(zip(('max_images','image_bytes','total_bytes','max_side','max_pixels'),
            (MAX_IMAGES,MAX_IMAGE_BYTES,MAX_TOTAL_IMAGE_BYTES,MAX_IMAGE_SIDE,MAX_IMAGE_PIXELS))),contract['limits'])
        for row in contract['engagement']:
            with self.subTest(row=row):self.assertEqual(engagement_action(row['verdict'],row['preferences'],explicit_mention=row.get('explicit_mention',False)),row['expected'])

    def test_raster_validation_preserves_bytes_and_image_only_authority(self):
        image=ImageInput(PNG,'image/png')
        self.assertEqual(image_geometry(PNG,'image/png'),(1,1))
        self.assertEqual(validate_images([image]),(image,))
        source=image_sources([image])[0]
        self.assertEqual((source.id,source.origin,source.url),('image-1','image',''))
        self.assertNotIn(base64.b64encode(PNG).decode(),source.text)
        self.assertEqual(image.data,PNG)

    def test_invalid_formats_identity_bombs_and_duplicates_are_rejected(self):
        for data,mime in ((b'<svg>'+b'x'*30,'image/png'),(PNG,'image/svg+xml'),(PNG[:20],'image/png'),
                          (PNG[:16]+struct.pack('>II',8193,1)+PNG[24:],'image/png'),
                          (PNG+b'x'*MAX_IMAGE_BYTES,'image/png')):
            with self.subTest(mime=mime,size=len(data)),self.assertRaises(ValueError):ImageInput(data,mime)
        with self.assertRaises(ValueError):ImageInput(PNG,'image/png','local-secret')
        with self.assertRaises(ValueError):validate_images([ImageInput(PNG,'image/png')]*2)
        with self.assertRaises(ValueError):validate_images([ImageInput(PNG,'image/png',f'image-{i}') for i in (1,2,3)]+[ImageInput(PNG,'image/png')])

    def test_supported_raster_header_variants_and_truncated_dimensions(self):
        def jpeg(width,height,marker=0xC0):
            return b'\xff\xd8\xff\xe0\x00\x04ab\xff'+bytes([marker])+struct.pack('>H',11)+b'\x08'+struct.pack('>HH',height,width)+b'\x01\x01\x11\x00\xff\xd9'
        def gif(width,height,version=b'GIF89a'):
            return version+struct.pack('<HH',width,height)+b'\x80\0\0'+b'\0'*6+b';'
        def webp(kind,width,height):
            if kind==b'VP8X':payload=b'\0'*4+(width-1).to_bytes(3,'little')+(height-1).to_bytes(3,'little')
            elif kind==b'VP8L':payload=b'\x2f'+struct.pack('<I',(width-1)|((height-1)<<14))+b'\0'*6
            else:payload=b'\0'*3+b'\x9d\x01\x2a'+struct.pack('<HH',width,height)+b'\0'*6
            chunk=kind+struct.pack('<I',len(payload))+payload+(b'\0' if len(payload)%2 else b'')
            return b'RIFF'+struct.pack('<I',len(chunk)+4)+b'WEBP'+chunk
        formats=[('jpeg-baseline','image/jpeg',lambda w,h:jpeg(w,h)),
                 ('jpeg-progressive','image/jpeg',lambda w,h:jpeg(w,h,0xC2)),
                 ('gif87','image/gif',lambda w,h:gif(w,h,b'GIF87a')),
                 ('gif89','image/gif',gif)]
        formats += [(kind.decode(),'image/webp',lambda w,h,kind=kind:webp(kind,w,h)) for kind in (b'VP8X',b'VP8L',b'VP8 ')]
        for label,mime,build in formats:
            with self.subTest(format=label):
                data=build(13,17)
                self.assertEqual(image_geometry(data,mime),(13,17))
                self.assertEqual(ImageInput(data,mime).data,data)
                with self.assertRaises(ValueError):image_geometry(data[:15],mime)
                with self.assertRaises(ValueError):image_geometry(build(8193,1),mime)
                with self.assertRaises(ValueError):image_geometry(build(8192,8192),mime)

    def test_total_image_budget_rejects_three_individually_allowed_inputs(self):
        data=PNG+b'\0'*(3*1024*1024-len(PNG))
        images=[ImageInput(data,'image/png',f'image-{index}') for index in (1,2,3)]
        with self.assertRaises(ValueError):validate_images(images)

CONTRACT_HASH='850849d4d97b865298cc8a90b43237d6a9afa453aa5e78b091193da90c4afa6d'
