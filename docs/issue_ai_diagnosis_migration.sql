SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS issue_ai_diagnoses (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    issue_id BIGINT UNSIGNED NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    source_updated_at DATETIME NOT NULL,
    model VARCHAR(100) DEFAULT NULL,
    diagnosis_json JSON DEFAULT NULL,
    diagnosis_text MEDIUMTEXT DEFAULT NULL,
    error_message TEXT DEFAULT NULL,
    attempt_count SMALLINT UNSIGNED NOT NULL DEFAULT 0,
    started_at DATETIME DEFAULT NULL,
    completed_at DATETIME DEFAULT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_issue_ai_diagnoses_issue (issue_id),
    KEY idx_issue_ai_diagnoses_status_created (status, created_at),
    CONSTRAINT fk_issue_ai_diagnoses_issue
        FOREIGN KEY (issue_id) REFERENCES issues(issue_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    CONSTRAINT chk_issue_ai_diagnoses_status
        CHECK (status IN ('pending', 'running', 'completed', 'failed', 'skipped'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
