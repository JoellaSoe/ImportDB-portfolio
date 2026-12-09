-- Compliance request log, send history, reply links, and received attachment queue.
-- Run against the live ImportToys database after inspecting.

CREATE TABLE IF NOT EXISTS imap_sync_state (
    source VARCHAR(64) PRIMARY KEY,
    last_uid BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO imap_sync_state (source, last_uid)
SELECT 'amazon', COALESCE(last_uid, 0)
FROM imap_state
WHERE id = 1
ON DUPLICATE KEY UPDATE last_uid = VALUES(last_uid);

INSERT INTO imap_sync_state (source, last_uid)
VALUES ('compliance', 0)
ON DUPLICATE KEY UPDATE last_uid = last_uid;

ALTER TABLE compliance_document_requests
    ADD COLUMN request_code VARCHAR(32) NULL AFTER id,
    ADD COLUMN last_reply_at DATETIME NULL AFTER sent_at,
    ADD COLUMN updated_at DATETIME NULL AFTER created_at;

CREATE UNIQUE INDEX ux_compliance_request_code
    ON compliance_document_requests (request_code);

CREATE UNIQUE INDEX ux_compliance_product_supplier
    ON compliance_document_requests (idProductInfo, canonical_supplier_name);

CREATE TABLE IF NOT EXISTS compliance_request_sends (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    request_id BIGINT NOT NULL,
    recipient_email VARCHAR(255) NOT NULL,
    subject VARCHAR(500) NOT NULL,
    body MEDIUMTEXT NOT NULL,
    status VARCHAR(32) NOT NULL,
    error_message TEXT NULL,
    message_id VARCHAR(255) NULL,
    source_type VARCHAR(64) NULL,
    source_id BIGINT NULL,
    sent_by VARCHAR(255) NULL,
    sent_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX ix_compliance_request_sends_request (request_id),
    INDEX ix_compliance_request_sends_message_id (message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS compliance_request_emails (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    request_id BIGINT NOT NULL,
    message_uid BIGINT NOT NULL,
    match_type VARCHAR(32) NOT NULL,
    matched_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY ux_compliance_request_email (request_id, message_uid),
    INDEX ix_compliance_request_emails_uid (message_uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS compliance_request_attachments (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    request_id BIGINT NOT NULL,
    message_uid BIGINT NOT NULL,
    imap_attachment_id BIGINT NULL,
    filename VARCHAR(512) NULL,
    content_type VARCHAR(255) NULL,
    size_bytes BIGINT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'received',
    classified_doc_type VARCHAR(64) NULL,
    product_document_id BIGINT NULL,
    classified_at DATETIME NULL,
    classified_by VARCHAR(255) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY ux_compliance_attachment (request_id, message_uid, imap_attachment_id, filename),
    INDEX ix_compliance_request_attachments_request (request_id),
    INDEX ix_compliance_request_attachments_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
