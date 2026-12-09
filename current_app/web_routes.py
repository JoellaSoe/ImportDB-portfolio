"""Register application routes in their established matching order."""

from flask_login import login_required
from roles import ROLE_ADMIN
from routes.amazon_cases import (
    amazon_case_detail,
    amazon_cases,
    amazon_cases_backfill,
    amazon_inbox,
)
from routes.amazon_fees import (
    api_fee_audit,
    api_fees_estimates_batch,
    fee_audit,
    fees_estimate_for_asin_from_db,
)
from routes.amazon_tax_reports import download_tax_report, request_tax_report, tax_reports
from routes.authentication import (
    change_password,
    favicon,
    login,
    logout,
    manage_users,
    two_factor_login,
    update_user_role,
    update_user_status,
)
from routes.catalog_lookups import api_product_route, get_stellingen_for_asin, nonstickered
from routes.compliance import (
    compliance_attachment_classify,
    compliance_attachment_dismiss,
    compliance_attachment_download,
    compliance_request_send,
    compliance_requests,
)
from routes.container_labels import (
    container_import_mixed_box_print_labels,
    container_import_print_labels_only,
    container_line_four_labels_pdf,
)
from routes.container_lines import (
    container_import_create_line,
    container_import_create_mixed_box,
    container_import_delete_line,
    container_import_delete_mixed_box,
    container_import_get_line_pallets,
    container_import_mixed_box_revert_printed,
    container_import_mixed_box_transfer,
    container_import_revert_printed,
    container_import_save_line_pallets,
    container_import_transfer_only,
    container_import_update_line,
    container_import_update_mixed_box,
    container_import_update_status,
)
from routes.container_queue import (
    container_product_queue,
    container_product_queue_add_to_container,
    container_product_queue_create_row,
    container_product_queue_delete_row,
    container_product_queue_import_confirm,
    container_product_queue_import_preview,
    container_product_queue_move_container,
    container_product_queue_return_to_queue,
    container_product_queue_update_row,
)
from routes.container_uploads import (
    container_import,
    container_import_customs_summary,
    container_import_customs_summary_export,
    container_import_delete_upload,
    container_import_export_excel,
    container_import_ui,
    container_import_ui_create_empty,
    container_import_ui_view,
    container_import_update_reference_number,
    container_import_update_stored_name,
    container_import_view,
    frontpage_form,
)
from routes.exports import (
    csv_export_multiple_status,
    delete_csv_export_multiple,
    delete_preset,
    download_csv_export_multiple,
    export_csv_multiple,
    get_all_tables,
    get_columns_multiple,
    get_presets,
    save_preset,
    start_csv_export_multiple,
)
from routes.fba_shipments import (
    ajax_search_shipments,
    api_shipment_tracking_history,
    auto_print_labels,
    cancel_shipment,
    decrease_shipment_inventory,
    four_labels_form,
    four_labels_pdf,
    list_shipments_with_boxes,
    mark_amazon_tracking_checked,
    packing_slip,
    print_product_labels,
    reprint_dpd_label,
    set_label_quantities,
    shipment_details_html,
    v0_create_partnered_spd,
    v0_new_shipment_page,
    view_dpd_data,
)
from routes.fba_usa import fba_usa_deduct_globalusa, fba_usa_shipments
from routes.invoices import (
    api_product_receiving_context,
    delete_invoice,
    invoice_detail,
    invoice_edit,
    invoice_pdf,
    invoice_set_comment,
    invoices_list,
    invoices_new,
    received_unlinked,
    toggle_invoice_complete,
)
from routes.issues import (
    issue_add_comment,
    issue_claim,
    issue_create,
    issue_detail,
    issue_handover,
    issue_link_product,
    issue_marketplace_update,
    issue_suggest_email_response,
    issue_translate_email,
    issue_update,
    issue_update_documents,
    issues_list,
)
from routes.keepa import keepa_search, refresh_keepa_route
from routes.legacy_amazon_listings import (
    amazon_listings,
    amazon_listings_bulk_delete,
    amazon_listings_new,
    amazon_listings_restrictions,
    amazon_marketplace_participations,
    notbuybox,
)
from routes.mrn import api_mrn_search, mrn, toggle_checkmark_mrn
from routes.operations import cron_health, list_registered_routes, log_test, serve_app_log
from routes.product_admin import (
    add_product_set,
    audit_logs,
    delete_product,
    delete_products,
    deleted_product_details,
    deleted_products,
    product_creation,
    product_history,
    restore_product,
)
from routes.product_details import (
    product_detail,
    product_detail_sales_data,
    product_keepa_data,
    sales_data,
    update_inventory_all,
)
from routes.product_search import search, search_ajax, search_results
from routes.product_uploads import (
    delete_photo,
    delete_product_pdf,
    delete_product_pdf_extra,
    download_product_pdf,
    download_product_pdf_extra,
)
from routes.purchasing import (
    add_purchase,
    add_purchase_details,
    api_product_asin_exists,
    complete_purchase,
    delete_purchase,
    delete_purchase_detail,
    edit_purchase,
    edit_purchase_detail,
    purchase_management,
)
from routes.receiving import (
    add_received_products,
    add_shipment,
    add_shipment_details,
    delete_shipment,
    edit_item,
    edit_shipment,
    get_missing_fields,
    get_product_info,
    get_shipment_details,
    received_products,
    toggle_checkmark,
    toggle_checkmark_mrn_batch,
)
from routes.warehouse import (
    adjust_stickered,
    bulk_set_pallet_size,
    empty_stelling,
    empty_stellingen_page,
    fetch_stellingen,
    get_empty_stellingen_by_location,
    get_stellingen_by_location,
    manage_products_for_stelling,
    manage_stellingen_for_product,
    move_pallets,
    product_voorraad,
    search_products,
    stelling_products,
)
from shipments_blueprint import ship_bp
from web_access import role_required_minimum


def register_web_routes(app, limiter):
    """Register routes with their legacy endpoint names and rule order."""
    app.add_url_rule('/account/password', view_func=change_password, methods=['GET', 'POST'])

    app.add_url_rule('/admin/users', view_func=manage_users, methods=['GET', 'POST'])

    app.add_url_rule('/admin/users/<int:user_id>/role', view_func=update_user_role, methods=['POST'])

    app.add_url_rule('/admin/users/<int:user_id>/status', view_func=update_user_status, methods=['POST'])

    app.add_url_rule('/favicon.ico', view_func=favicon)

    app.add_url_rule('/login', view_func=limiter.limit("10 per minute")(login), methods=['GET', 'POST'])

    app.add_url_rule('/login/2fa', view_func=limiter.limit("5 per minute")(two_factor_login), methods=['GET', 'POST'])

    app.add_url_rule('/logout', view_func=logout)

    app.add_url_rule(
        "/app.log",
        view_func=login_required(role_required_minimum(ROLE_ADMIN)(serve_app_log)),
        methods=["GET"],
    )

    app.add_url_rule('/empty-stellingen', view_func=empty_stellingen_page, methods=['GET'])

    app.add_url_rule('/get_stellingen_by_location', view_func=get_stellingen_by_location, methods=['GET'])

    app.add_url_rule('/api/stellingen/<int:product_id>', view_func=fetch_stellingen, methods=['GET'])

    app.add_url_rule('/search', view_func=search, methods=['GET', 'POST'])

    app.add_url_rule('/product_voorraad', view_func=product_voorraad, methods=['GET'])

    app.add_url_rule('/stelling_products', view_func=stelling_products, methods=['GET'])

    app.add_url_rule('/empty_stelling', view_func=empty_stelling, methods=['POST'])

    app.add_url_rule('/stelling/<int:stelling_id>/manage', view_func=manage_products_for_stelling, methods=['GET', 'POST'])

    app.add_url_rule('/search_products', view_func=search_products, methods=['GET'])

    app.add_url_rule('/product/<int:product_id>/manage', view_func=manage_stellingen_for_product, methods=['GET', 'POST'])

    app.add_url_rule('/get_empty_stellingen_by_location', view_func=get_empty_stellingen_by_location, methods=['GET'])

    app.add_url_rule('/adjust_stickered/<int:stelling_id>/<int:product_id>', view_func=adjust_stickered, methods=['POST'])

    app.add_url_rule('/move_pallets', view_func=move_pallets, methods=['GET', 'POST'])

    app.add_url_rule('/bulk_set_pallet_size', view_func=bulk_set_pallet_size, methods=['GET', 'POST'])

    app.add_url_rule('/audit', view_func=audit_logs, methods=['GET'])

    app.add_url_rule('/product/<int:idProductInfo>/history', view_func=product_history)

    app.add_url_rule('/deleted_products', view_func=deleted_products)

    app.add_url_rule('/deleted_products/<int:audit_id>', view_func=deleted_product_details)

    app.add_url_rule('/invoices', view_func=invoices_list, methods=['GET'])

    app.add_url_rule('/invoices/<int:invoice_id>/delete', view_func=delete_invoice, methods=['POST'])

    app.add_url_rule("/invoices/<int:invoice_id>/toggle_complete", view_func=toggle_invoice_complete, methods=["POST"])

    app.add_url_rule('/invoices/new', view_func=invoices_new, methods=['GET', 'POST'])

    app.add_url_rule("/invoices/<int:invoice_id>/comment", view_func=invoice_set_comment, methods=["POST"])

    app.add_url_rule('/invoices/<int:invoice_id>', view_func=invoice_detail)

    app.add_url_rule('/invoices/<int:invoice_id>/pdf', view_func=invoice_pdf)

    app.add_url_rule('/invoices/<int:invoice_id>/edit', view_func=invoice_edit, methods=['GET', 'POST'])

    app.add_url_rule('/received/unlinked', view_func=received_unlinked, methods=['GET'])

    app.add_url_rule('/api/product_receiving_context', view_func=api_product_receiving_context, methods=['GET'])

    app.add_url_rule('/restore_product', view_func=restore_product, methods=['POST'])

    app.add_url_rule('/search_ajax', view_func=search_ajax, methods=['GET'])

    app.add_url_rule('/product/<int:idProductInfo>/delete_photo/<filename>', view_func=delete_photo, methods=['POST'])

    app.add_url_rule('/delete_products', view_func=role_required_minimum(ROLE_ADMIN)(delete_products), methods=['POST'])

    app.add_url_rule('/delete_product/<int:idProductInfo>', view_func=role_required_minimum(ROLE_ADMIN)(delete_product), methods=['POST'])

    app.add_url_rule('/update_inventory_all', view_func=update_inventory_all, methods=['POST'])

    app.add_url_rule('/', view_func=search_results)

    app.add_url_rule('/sales_data', view_func=sales_data, methods=['GET'])

    app.add_url_rule('/product/<int:idProductInfo>/download_pdf/<doc_type>', view_func=download_product_pdf, methods=['GET'])

    app.add_url_rule('/product/<int:idProductInfo>/delete_pdf/<doc_type>', view_func=delete_product_pdf, methods=['POST'])

    app.add_url_rule('/product/<int:idProductInfo>', view_func=product_detail, methods=['GET', 'POST'])

    app.add_url_rule('/product/<int:idProductInfo>/keepa_data', view_func=product_keepa_data)

    app.add_url_rule('/product/<int:idProductInfo>/sales_data', view_func=product_detail_sales_data, methods=['GET'])

    app.add_url_rule('/product/<int:idProductInfo>/add_set', view_func=add_product_set, methods=['POST'])

    app.add_url_rule('/add_purchase', view_func=add_purchase, methods=['POST'])

    app.add_url_rule('/complete_purchase/<int:purchase_id>', view_func=complete_purchase, methods=['POST'])

    app.add_url_rule("/compliance/requests", view_func=compliance_requests, methods=["GET"])

    app.add_url_rule("/compliance/requests/send", view_func=compliance_request_send, methods=["POST"])

    app.add_url_rule("/compliance/attachments/<int:queue_id>/download", view_func=compliance_attachment_download, methods=["GET"])

    app.add_url_rule("/compliance/attachments/<int:queue_id>/classify", view_func=compliance_attachment_classify, methods=["POST"])

    app.add_url_rule("/compliance/attachments/<int:queue_id>/dismiss", view_func=compliance_attachment_dismiss, methods=["POST"])

    app.add_url_rule('/add_purchase_details', view_func=add_purchase_details, methods=['POST', 'GET'])

    app.add_url_rule('/api/product_asin_exists', view_func=api_product_asin_exists)

    app.add_url_rule('/add_shipment', view_func=add_shipment, methods=['GET', 'POST'])

    app.add_url_rule('/add_shipment_details', view_func=add_shipment_details, methods=['POST', 'GET'])

    app.add_url_rule('/get_shipment_details', view_func=get_shipment_details, methods=['GET'])

    app.add_url_rule('/get_missing_fields', view_func=get_missing_fields, methods=['GET'])

    app.add_url_rule('/toggle_checkmark_mrn_batch', view_func=toggle_checkmark_mrn_batch, methods=['POST'])

    app.add_url_rule('/toggle_checkmark/<int:received_product_id>', view_func=toggle_checkmark, methods=['POST'])

    app.add_url_rule('/received_products', view_func=received_products, methods=['GET'])

    app.add_url_rule('/get_product_info', view_func=get_product_info, methods=['GET'])

    app.add_url_rule('/product/<int:idProductInfo>/pdf-extra/<int:doc_id>/download', view_func=download_product_pdf_extra)

    app.add_url_rule('/product/<int:idProductInfo>/pdf-extra/<int:doc_id>/delete', view_func=delete_product_pdf_extra, methods=['POST'])

    app.add_url_rule('/add_received_products', view_func=add_received_products, methods=['POST'])

    app.add_url_rule('/purchase_management', view_func=purchase_management, methods=['GET', 'POST'])

    app.add_url_rule('/edit_purchase/<int:purchase_id>', view_func=edit_purchase, methods=['GET', 'POST'])

    app.add_url_rule('/delete_purchase/<int:purchase_id>', view_func=delete_purchase, methods=['POST'])

    app.add_url_rule('/edit_shipment/<int:shipment_id>', view_func=edit_shipment, methods=['GET', 'POST'])

    app.add_url_rule('/delete_shipment/<int:shipment_id>', view_func=delete_shipment, methods=['POST'])

    app.add_url_rule('/product_creation', view_func=product_creation, methods=['GET', 'POST'])

    app.add_url_rule('/edit_item', view_func=edit_item, methods=['POST'])

    app.add_url_rule('/edit_purchase_detail/<int:purchase_detail_id>', view_func=edit_purchase_detail, methods=['GET', 'POST'])

    app.add_url_rule('/delete_purchase_detail/<int:purchase_detail_id>', view_func=delete_purchase_detail, methods=['POST'])

    app.add_url_rule('/get_all_tables', view_func=get_all_tables, methods=['GET'])

    app.add_url_rule('/get_columns_multiple', view_func=get_columns_multiple, methods=['GET'])

    app.add_url_rule('/save_preset', view_func=save_preset, methods=['POST'])

    app.add_url_rule('/delete_preset', view_func=delete_preset, methods=['POST'])

    app.add_url_rule('/get_presets', view_func=get_presets, methods=['GET'])

    app.add_url_rule('/start_csv_export_multiple', view_func=role_required_minimum(ROLE_ADMIN)(start_csv_export_multiple), methods=['POST'])

    app.add_url_rule('/csv_export_multiple_status/<job_id>', view_func=role_required_minimum(ROLE_ADMIN)(csv_export_multiple_status), methods=['GET'])

    app.add_url_rule('/download_csv_export_multiple/<job_id>', view_func=role_required_minimum(ROLE_ADMIN)(download_csv_export_multiple), methods=['GET'])

    app.add_url_rule('/export_csv_multiple', view_func=role_required_minimum(ROLE_ADMIN)(export_csv_multiple), methods=['GET'])

    app.add_url_rule('/delete_csv_export_multiple/<job_id>', view_func=role_required_minimum(ROLE_ADMIN)(delete_csv_export_multiple), methods=['POST'])

    app.add_url_rule('/marketplace_participation', view_func=amazon_marketplace_participations, methods=['GET'])

    app.register_blueprint(ship_bp)

    app.add_url_rule("/fees-estimate/<asin>/<marketplace_id>", view_func=fees_estimate_for_asin_from_db, methods=["GET"])

    app.add_url_rule('/nonstickered', view_func=nonstickered)

    app.add_url_rule('/listing-restrictions/<asin>', view_func=amazon_listings_restrictions, methods=['GET'])

    app.add_url_rule('/decrease_shipment_inventory/<shipment_id>', view_func=decrease_shipment_inventory, methods=['POST'])

    app.add_url_rule("/ops/cron-health", view_func=cron_health)

    app.add_url_rule("/fba/usa", view_func=fba_usa_shipments)

    app.add_url_rule("/fba/usa/<int:shipment_id>/deduct", view_func=fba_usa_deduct_globalusa, methods=["POST"])

    app.add_url_rule('/ajax_search_shipments', view_func=ajax_search_shipments)

    app.add_url_rule('/auto_print_labels/<shipment_id>', view_func=auto_print_labels, methods=["GET", "POST"])

    app.add_url_rule('/mark_amazon_tracking_checked/<shipment_id>', view_func=mark_amazon_tracking_checked, methods=["POST"])

    app.add_url_rule('/reprint_dpd_label/<shipment_id>/<box_id>', view_func=reprint_dpd_label, methods=["GET", "POST"])

    app.add_url_rule('/api/shipment_tracking_history/<shipment_id>', view_func=api_shipment_tracking_history)

    app.add_url_rule('/api/cancel-shipment/<inbound_plan_id>', view_func=role_required_minimum(ROLE_ADMIN)(cancel_shipment), methods=['POST'])

    app.add_url_rule('/packing_slip/<shipment_id>', view_func=packing_slip)

    app.add_url_rule('/print_product_labels/<shipment_id>', view_func=print_product_labels)

    app.add_url_rule('/print_product_labels', view_func=print_product_labels, defaults={'shipment_id': None})

    app.add_url_rule('/view_dpd_data/<shipment_id>', view_func=view_dpd_data)

    app.add_url_rule('/shipment_details_html/<shipment_id>', view_func=shipment_details_html)

    app.add_url_rule('/list_shipments_with_boxes', view_func=list_shipments_with_boxes)

    app.add_url_rule('/toggle_checkmark_mrn/<id>', view_func=toggle_checkmark_mrn, methods=['POST'])

    app.add_url_rule('/mrn', view_func=mrn, methods=['GET'])

    app.add_url_rule('/api/mrn_search', view_func=api_mrn_search, methods=['GET'])

    app.add_url_rule('/notbuybox/<marketplace_id>', view_func=notbuybox)

    app.add_url_rule('/notbuybox/', view_func=notbuybox, defaults={'marketplace_id':'A1PA6795UKMFR9'})

    app.add_url_rule('/api/product/<asin>', view_func=api_product_route)

    app.add_url_rule('/four_labels', view_func=four_labels_form, methods=['GET'])

    app.add_url_rule('/four_labels/pdf', view_func=four_labels_pdf, methods=['POST'])

    app.add_url_rule('/frontpage', view_func=frontpage_form, methods=['GET', 'POST'])

    app.add_url_rule('/api/stellingen/<asin>', view_func=get_stellingen_for_asin)

    app.add_url_rule('/container_line/four_labels/pdf', view_func=container_line_four_labels_pdf, methods=['POST'])

    app.add_url_rule("/log-test", view_func=log_test)

    app.add_url_rule('/shipments/v0/new', view_func=v0_new_shipment_page)

    app.add_url_rule('/api/v0/partnered-spd', view_func=v0_create_partnered_spd, methods=['POST'])

    app.add_url_rule("/refresh_keepa/<asin>", view_func=refresh_keepa_route, methods=["POST"])

    app.add_url_rule("/keepa/search", view_func=keepa_search, methods=["GET", "POST"])

    app.add_url_rule("/set_label_quantities/<shipment_id>", view_func=set_label_quantities, methods=["POST"])

    app.add_url_rule("/container_import", view_func=container_import, methods=["GET", "POST"])

    app.add_url_rule("/container_import/<int:upload_id>", view_func=container_import_view, methods=["GET"])

    app.add_url_rule("/container_import/ui", view_func=container_import_ui, methods=["GET"])

    app.add_url_rule("/container_import/ui/<int:upload_id>", view_func=container_import_ui_view, methods=["GET"])

    app.add_url_rule("/container_queue", view_func=container_product_queue, methods=["GET"])

    app.add_url_rule("/container_queue/import/preview", view_func=container_product_queue_import_preview, methods=["POST"])

    app.add_url_rule("/container_queue/import/<token>/confirm", view_func=container_product_queue_import_confirm, methods=["POST"])

    app.add_url_rule("/container_queue/rows", view_func=container_product_queue_create_row, methods=["POST"])

    app.add_url_rule("/container_queue/rows/<int:queue_id>", view_func=container_product_queue_update_row, methods=["POST"])

    app.add_url_rule("/container_queue/rows/<int:queue_id>/delete", view_func=container_product_queue_delete_row, methods=["POST"])

    app.add_url_rule("/container_queue/rows/<int:queue_id>/add-to-container", view_func=container_product_queue_add_to_container, methods=["POST"])

    app.add_url_rule("/container_queue/rows/<int:queue_id>/return-to-queue", view_func=container_product_queue_return_to_queue, methods=["POST"])

    app.add_url_rule("/container_queue/rows/<int:queue_id>/move-container", view_func=container_product_queue_move_container, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/status", view_func=container_import_update_status, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/export_excel", view_func=container_import_export_excel, methods=["GET"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>", view_func=container_import_update_line, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>/pallets", view_func=container_import_get_line_pallets, methods=["GET"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>/pallets", view_func=container_import_save_line_pallets, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>/transfer", view_func=container_import_transfer_only, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/mixed_boxes/<int:mixed_box_id>/transfer", view_func=container_import_mixed_box_transfer, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/mixed_boxes/<int:mixed_box_id>/revert_printed", view_func=container_import_mixed_box_revert_printed, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/mixed_boxes/<int:mixed_box_id>/print_labels", view_func=container_import_mixed_box_print_labels, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>/print_labels", view_func=container_import_print_labels_only, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines", view_func=container_import_create_line, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/mixed_boxes", view_func=container_import_create_mixed_box, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/mixed_boxes/<int:mixed_box_id>", view_func=container_import_update_mixed_box, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/mixed_boxes/<int:mixed_box_id>/delete", view_func=container_import_delete_mixed_box, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>/delete", view_func=container_import_delete_line, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/lines/<int:line_id>/revert_printed", view_func=container_import_revert_printed, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/customs_summary", view_func=container_import_customs_summary, methods=["GET"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/customs_summary/export", view_func=container_import_customs_summary_export, methods=["POST"])

    app.add_url_rule("/container_import/ui/create", view_func=container_import_ui_create_empty, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/delete", view_func=container_import_delete_upload, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/stored_name", view_func=container_import_update_stored_name, methods=["POST"])

    app.add_url_rule("/container_import/ui/<int:upload_id>/reference_number", view_func=container_import_update_reference_number, methods=["POST"])

    app.add_url_rule(
        "/__routes",
        endpoint="__routes",
        view_func=role_required_minimum(ROLE_ADMIN)(list_registered_routes),
    )

    app.add_url_rule("/fee-audit", view_func=fee_audit, methods=["GET"])

    app.add_url_rule("/api/fee-audit", view_func=api_fee_audit, methods=["GET"])

    app.add_url_rule("/api/fees-estimates", view_func=api_fees_estimates_batch, methods=["POST"])

    app.add_url_rule("/amazon/inbox", view_func=amazon_inbox, methods=["GET"])

    app.add_url_rule("/amazon/cases", view_func=amazon_cases, methods=["GET"])

    app.add_url_rule("/amazon/cases/<int:case_pk>", view_func=amazon_case_detail, methods=["GET", "POST"])

    app.add_url_rule("/amazon/cases/backfill", view_func=amazon_cases_backfill, methods=["POST"])

    app.add_url_rule("/amazon/listings/new", view_func=amazon_listings_new, methods=["GET", "POST"])

    app.add_url_rule("/amazon/listings", view_func=amazon_listings, methods=["GET", "POST"])

    app.add_url_rule("/get-report", view_func=tax_reports, methods=["GET"])

    app.add_url_rule("/get-report/request", view_func=request_tax_report, methods=["POST"])

    app.add_url_rule("/get-report/<report_id>/download", view_func=download_tax_report, methods=["GET"])

    app.add_url_rule("/amazon/listings/bulk-delete", view_func=amazon_listings_bulk_delete, methods=["GET", "POST"])

    app.add_url_rule("/issues/<int:issue_id>/emails/<int:message_uid>/translate", view_func=issue_translate_email, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/emails/<int:message_uid>/suggest-response", view_func=issue_suggest_email_response, methods=["POST"])

    app.add_url_rule("/issues", view_func=issues_list)

    app.add_url_rule("/issues/new", view_func=issue_create, methods=["GET", "POST"])

    app.add_url_rule("/issues/<int:issue_id>", view_func=issue_detail, methods=["GET"])

    app.add_url_rule("/issues/<int:issue_id>/claim", view_func=issue_claim, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/update", view_func=issue_update, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/handover", view_func=issue_handover, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/link-product", view_func=issue_link_product, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/comment", view_func=issue_add_comment, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/documents", view_func=issue_update_documents, methods=["POST"])

    app.add_url_rule("/issues/<int:issue_id>/marketplaces/<int:marketplace_row_id>/update", view_func=issue_marketplace_update, methods=["POST"])
