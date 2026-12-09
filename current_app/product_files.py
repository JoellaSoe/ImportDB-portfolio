"""File storage and upload validation shared by product and compliance views."""

import logging
import os
import re
import uuid

from flask import current_app
from werkzeug.utils import secure_filename

ALLOWED_EXCEL_MIME_TYPES = {
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.ms-excel',
    '', 'application/octet-stream'
}

ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
ALLOWED_PDF_EXTENSIONS = {'pdf'}
ALLOWED_IMAGE_MIME_TYPES = {'image/png', 'image/jpeg', 'image/gif', '', 'application/octet-stream'}
ALLOWED_PDF_MIME_TYPES = {'application/pdf', 'application/x-pdf', '', 'application/octet-stream'}


def allowed_image_file(filename, mimetype=None):
    return (
        '.' in filename
        and filename.rsplit('.', 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS
        and (mimetype is None or (mimetype or '').lower() in ALLOWED_IMAGE_MIME_TYPES)
    )


def allowed_pdf_file(filename, mimetype=None):
    return (
        '.' in filename
        and filename.rsplit('.', 1)[1].lower() in ALLOWED_PDF_EXTENSIONS
        and (mimetype is None or (mimetype or '').lower() in ALLOWED_PDF_MIME_TYPES)
    )


def get_product_pdf_upload_folder():
    return current_app.config['PRODUCT_DOCS_FOLDER']


def get_unique_filename(product_id, ext):
    """
    Generates a unique filename for the given product_id and file extension.
    It starts with a suffix of 1 and increments until a filename is available.
    """
    counter = 1
    base_name = f"{product_id}"
    new_filename = secure_filename(f"{base_name}_{counter}{ext}")
    upload_folder = current_app.config['UPLOAD_FOLDER']
    full_path = os.path.join(upload_folder, new_filename)
    while os.path.exists(full_path):
        counter += 1
        new_filename = secure_filename(f"{base_name}_{counter}{ext}")
        full_path = os.path.join(upload_folder, new_filename)
    return new_filename


def save_product_pdf(file, idProductInfo, doc_type):
    extension = file.filename.rsplit('.', 1)[1].lower()
    safe_doc_type = re.sub(r'[^a-zA-Z0-9_]+', '_', doc_type)
    new_filename = f"{idProductInfo}_{safe_doc_type}_{uuid.uuid4().hex}.{extension}"
    file_path = os.path.join(current_app.config['PRODUCT_DOCS_FOLDER'], new_filename)
    file.save(file_path)
    return new_filename


def delete_product_pdf_file(filename):
    if not filename:
        return
    safe_filename = secure_filename(os.path.basename(filename))
    if safe_filename != filename:
        logging.warning("Rejected unsafe product PDF filename for delete: %s", filename)
        return
    file_path = os.path.join(current_app.config['PRODUCT_DOCS_FOLDER'], safe_filename)
    if os.path.exists(file_path):
        os.remove(file_path)


def save_product_pdf_extra(file, idProductInfo, doc_type):
    upload_folder = get_product_pdf_upload_folder()

    if not os.path.exists(upload_folder):
        os.makedirs(upload_folder)

    original_name = secure_filename(file.filename)
    extension = original_name.rsplit('.', 1)[1].lower()
    unique_part = uuid.uuid4().hex
    safe_doc_type = re.sub(r'[^a-zA-Z0-9_-]+', '_', doc_type.strip().lower())

    new_filename = f"{idProductInfo}_{safe_doc_type}_{unique_part}.{extension}"
    file_path = os.path.join(upload_folder, new_filename)
    file.save(file_path)

    return new_filename, original_name


def save_product_pdf_bytes(data, original_filename, idProductInfo, doc_type):
    upload_folder = get_product_pdf_upload_folder()
    os.makedirs(upload_folder, exist_ok=True)

    original_name = secure_filename(original_filename or "compliance-document.pdf")
    if "." in original_name:
        extension = original_name.rsplit(".", 1)[1].lower()
    else:
        extension = "pdf"
        original_name = f"{original_name}.pdf"

    unique_part = uuid.uuid4().hex
    safe_doc_type = re.sub(r'[^a-zA-Z0-9_-]+', '_', doc_type.strip().lower())
    new_filename = f"{idProductInfo}_{safe_doc_type}_{unique_part}.{extension}"

    with open(os.path.join(upload_folder, new_filename), "wb") as fh:
        fh.write(data)

    return new_filename, original_name


def save_product_image_bytes(data, original_filename, idProductInfo, content_type=None):
    upload_folder = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_folder, exist_ok=True)

    safe_name = secure_filename(original_filename or "")
    extension = safe_name.rsplit(".", 1)[1].lower() if "." in safe_name else ""
    if extension not in ALLOWED_IMAGE_EXTENSIONS:
        content_type_extensions = {
            "image/png": "png",
            "image/jpeg": "jpg",
            "image/gif": "gif",
        }
        extension = content_type_extensions.get((content_type or "").lower(), "")

    if extension not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError("Allowed image file types are png, jpg, jpeg, gif.")

    new_filename = get_unique_filename(idProductInfo, f".{extension}")
    with open(os.path.join(upload_folder, new_filename), "wb") as fh:
        fh.write(data)

    return new_filename


def product_has_uploaded_images(idProductInfo):
    upload_folder = current_app.config["UPLOAD_FOLDER"]

    if not idProductInfo or not os.path.exists(upload_folder):
        return 0

    prefix = f"{idProductInfo}_"

    for filename in os.listdir(upload_folder):
        if filename.startswith(prefix) and filename.lower().rsplit(".", 1)[-1] in ALLOWED_IMAGE_EXTENSIONS:
            return 1

    return 0
