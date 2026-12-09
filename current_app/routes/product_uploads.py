"""HTTP handlers for product images and PDF documents."""

import logging
import os
import re

from flask import abort, current_app, flash, redirect, request, send_from_directory, url_for
from flask_login import login_required
from werkzeug.utils import secure_filename

from db import execute_query, fetch_one
from product_files import (
    ALLOWED_IMAGE_EXTENSIONS, allowed_image_file, allowed_pdf_file, delete_product_pdf_file,
    get_product_pdf_upload_folder, save_product_pdf_extra,
)


def handle_product_photo_upload(idProductInfo):
    logging.debug("Processing photo upload submission.")

    if "photo" not in request.files:
        flash("No file part in the request.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    files = [file for file in request.files.getlist("photo") if file.filename]

    if not files:
        flash("No file selected for uploading.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    if any(not allowed_image_file(file.filename, file.mimetype) for file in files):
        flash("Allowed file types are png, jpg, jpeg, gif", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    upload_folder = current_app.config["UPLOAD_FOLDER"]

    if not os.path.exists(upload_folder):
        os.makedirs(upload_folder)

    existing_files = os.listdir(upload_folder)
    pattern = re.compile(
        rf"^{idProductInfo}_(\d+)\.({'|'.join(ALLOWED_IMAGE_EXTENSIONS)})$",
        re.IGNORECASE
    )

    max_index = 0

    for filename in existing_files:
        match = pattern.match(filename)
        if match:
            max_index = max(max_index, int(match.group(1)))

    for new_index, file in enumerate(files, start=max_index + 1):
        extension = file.filename.rsplit(".", 1)[1].lower()
        new_filename = f"{idProductInfo}_{new_index}.{extension}"
        file_path = os.path.join(upload_folder, new_filename)
        file.save(file_path)

    if len(files) == 1:
        flash("Photo uploaded successfully.", "success")
    else:
        flash(f"{len(files)} photos uploaded successfully.", "success")
    return redirect(url_for("product_detail", idProductInfo=idProductInfo))


def handle_product_main_pdf_upload(idProductInfo):
    logging.debug("Processing product PDF upload submission.")

    doc_type = (request.form.get("doc_type") or "").strip()
    files = request.files.getlist("pdf_file")

    valid_doc_types = {"ec_doc", "us_test_report", "eu_test_report", "cpc"}

    if doc_type not in valid_doc_types:
        flash("Invalid document type.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    valid_files = [
        f for f in files
        if f and f.filename and f.filename.strip()
    ]

    if not valid_files:
        flash("No PDF files selected for upload.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    for file in valid_files:
        if not allowed_pdf_file(file.filename, file.mimetype):
            flash(f"Only PDF files are allowed: {file.filename}", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    saved_files = []

    try:
        for file in valid_files:
            new_filename, original_name = save_product_pdf_extra(file, idProductInfo, doc_type)

            insert_ok = execute_query(
                """
                INSERT INTO product_pdf_documents (
                    idProductInfo,
                    doc_type,
                    filename,
                    original_filename,
                    is_primary,
                    uploaded_at
                )
                VALUES (%s, %s, %s, %s, 0, NOW())
                """,
                params=(idProductInfo, doc_type, new_filename, original_name)
            )

            if not insert_ok:
                delete_product_pdf_file(new_filename)
                raise RuntimeError(f"Database insert failed for file: {original_name}")

            saved_files.append(new_filename)

        flash(f"{len(saved_files)} PDF(s) uploaded successfully.", "success")

    except Exception as e:
        logging.exception("Error uploading PDFs for product %s", idProductInfo)

        for filename in saved_files:
            try:
                delete_product_pdf_file(filename)
            except Exception:
                logging.exception("Rollback delete failed for file %s", filename)

        flash(f"Error uploading extra PDFs: {e}", "error")

    return redirect(url_for("product_detail", idProductInfo=idProductInfo))


@login_required
def delete_photo(idProductInfo, filename):
    safe_filename = secure_filename(os.path.basename(filename))
    if safe_filename != filename or not safe_filename.startswith(f"{idProductInfo}_"):
        abort(400)
    file_path = os.path.join(current_app.config['UPLOAD_FOLDER'], safe_filename)

    if os.path.exists(file_path):
        try:
            os.remove(file_path)
            flash("Photo deleted successfully.", "success")
        except Exception as e:
            logging.error(f"Error deleting photo {filename}: {e}")
            flash(f"Failed to delete photo: {e}", "error")
    else:
        flash("Photo not found.", "warning")

    return redirect(url_for('product_detail', idProductInfo=idProductInfo))


@login_required
def download_product_pdf(idProductInfo, doc_type):
    field_map = {
        'ec_doc': 'ec_doc_pdf',
        'us_test_report': 'us_test_report_pdf',
        'eu_test_report': 'eu_test_report_pdf',
        'cpc': 'cpc_pdf',
    }

    if doc_type not in field_map:
        flash("Invalid document type.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))

    product = fetch_one(
        f"SELECT {field_map[doc_type]} AS filename FROM ProductInfo WHERE idProductInfo = %s",
        (idProductInfo,)
    )

    if not product or not product.get('filename'):
        flash("PDF not found.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))

    return send_from_directory(
        current_app.config['PRODUCT_DOCS_FOLDER'],
        product['filename'],
        as_attachment=True
    )


@login_required
def delete_product_pdf(idProductInfo, doc_type):
    field_map = {
        'ec_doc': 'ec_doc_pdf',
        'us_test_report': 'us_test_report_pdf',
        'eu_test_report': 'eu_test_report_pdf',
        'cpc': 'cpc_pdf',
    }

    if doc_type not in field_map:
        flash("Invalid document type.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))

    db_field = field_map[doc_type]

    product = fetch_one(
        f"SELECT {db_field} AS filename FROM ProductInfo WHERE idProductInfo = %s",
        (idProductInfo,)
    )

    if not product or not product.get('filename'):
        flash("PDF not found.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))

    try:
        delete_product_pdf_file(product['filename'])
        execute_query(
            f"UPDATE ProductInfo SET {db_field} = NULL WHERE idProductInfo = %s",
            (idProductInfo,)
        )
        flash("PDF deleted successfully.", "success")
    except Exception as e:
        logging.error(f"Error deleting PDF for product {idProductInfo}: {e}")
        flash(f"Error deleting PDF: {e}", "error")

    return redirect(url_for('product_detail', idProductInfo=idProductInfo))


@login_required
def download_product_pdf_extra(idProductInfo, doc_id):
    row = fetch_one("""
        SELECT id, filename, original_filename
        FROM product_pdf_documents
        WHERE id = %s AND idProductInfo = %s
        LIMIT 1
    """, (doc_id, idProductInfo))

    if not row:
        flash("PDF not found.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))

    upload_folder = get_product_pdf_upload_folder()

    return send_from_directory(
        upload_folder,
        row['filename'],
        as_attachment=True,
        download_name=row['original_filename'] or row['filename'],
        mimetype='application/pdf'
    )


@login_required
def delete_product_pdf_extra(idProductInfo, doc_id):
    row = fetch_one("""
        SELECT id, filename
        FROM product_pdf_documents
        WHERE id = %s AND idProductInfo = %s
        LIMIT 1
    """, (doc_id, idProductInfo))

    if not row:
        flash("PDF not found.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))

    try:
        execute_query(
            "DELETE FROM product_pdf_documents WHERE id = %s AND idProductInfo = %s",
            (doc_id, idProductInfo)
        )
        delete_product_pdf_file(row['filename'])
        flash("Extra PDF deleted successfully.", "success")
    except Exception as e:
        logging.error(f"Error deleting extra PDF {doc_id} for product {idProductInfo}: {e}")
        flash(f"Error deleting PDF: {e}", "error")

    return redirect(url_for('product_detail', idProductInfo=idProductInfo))
