"""Exercise product photo uploads without importing the full application."""
import io
import os
from pathlib import Path
import tempfile
import unittest

from flask import Flask, get_flashed_messages


class ProductPhotoUploadTests(unittest.TestCase):
    def setUp(self):
        from routes.product_uploads import handle_product_photo_upload

        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = Flask(__name__)
        self.app.config.update(SECRET_KEY='test', UPLOAD_FOLDER=self.folder.name)
        self.app.add_url_rule(
            '/product/<int:idProductInfo>', 'product_detail',
            handle_product_photo_upload, methods=['POST'],
        )
        self.client = self.app.test_client()

    def upload(self, files):
        with self.client:
            response = self.client.post('/product/42', data={'photo': files})
            messages = get_flashed_messages(with_categories=True)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, '/product/42')
        return messages

    def test_multiple_images_append_without_overwriting_existing_photos(self):
        existing = Path(self.folder.name, '42_7.JPG')
        existing.write_bytes(b'existing')
        Path(self.folder.name, '99_100.png').write_bytes(b'other product')
        messages = self.upload([
            (io.BytesIO(b'first'), 'front.PNG', 'image/png'),
            (io.BytesIO(b'second'), 'back.jpg', 'image/jpeg'),
        ])
        self.assertEqual(Path(self.folder.name, '42_8.png').read_bytes(), b'first')
        self.assertEqual(Path(self.folder.name, '42_9.jpg').read_bytes(), b'second')
        self.assertEqual(existing.read_bytes(), b'existing')
        self.assertIn(('success', '2 photos uploaded successfully.'), messages)

    def test_single_image_still_uploads(self):
        messages = self.upload([(io.BytesIO(b'photo'), 'front.jpg', 'image/jpeg')])
        self.assertEqual(Path(self.folder.name, '42_1.jpg').read_bytes(), b'photo')
        self.assertIn(('success', 'Photo uploaded successfully.'), messages)

    def test_invalid_extension_or_mime_rejects_batch_before_saving(self):
        for filename, mimetype in [('notes.txt', 'text/plain'), ('fake.jpg', 'text/html')]:
            with self.subTest(filename=filename):
                messages = self.upload([
                    (io.BytesIO(b'valid'), 'front.png', 'image/png'),
                    (io.BytesIO(b'invalid'), filename, mimetype),
                ])
                self.assertEqual(os.listdir(self.folder.name), [])
                self.assertTrue(any(category == 'error' for category, _ in messages))

    def test_empty_selection(self):
        messages = self.upload([(io.BytesIO(b''), '')])
        self.assertIn(('error', 'No file selected for uploading.'), messages)
        self.assertEqual(os.listdir(self.folder.name), [])


if __name__ == '__main__':
    unittest.main()
