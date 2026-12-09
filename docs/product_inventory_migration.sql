-- Split every non-Importtoys stock bucket by ProductInfo.
-- Importtoys remains the shared underlying-piece pool for linked set products.

-- Do not queue behind a busy application and block later readers. Stop the app
-- and database workers before running this migration. If a metadata lock is
-- still held, fail quickly so the blocker can be investigated first.
SET SESSION lock_wait_timeout = 10;

CREATE TABLE IF NOT EXISTS ProductInventory (
    idProductInfo BIGINT NOT NULL,
    reserved_usa INT NOT NULL DEFAULT 0,
    GlobalUSA INT NOT NULL DEFAULT 0,
    Amazon INT NOT NULL DEFAULT 0,
    Zapfilment INT NOT NULL DEFAULT 0,
    outbound INT NOT NULL DEFAULT 0,
    printed_usa INT NOT NULL DEFAULT 0,
    PRIMARY KEY (idProductInfo),
    CONSTRAINT fk_productinventory_product
        FOREIGN KEY (idProductInfo)
        REFERENCES ProductInfo (idProductInfo)
        ON DELETE CASCADE
        ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

CREATE TABLE IF NOT EXISTS ProductInventory_Audit (
    audit_id BIGINT NOT NULL AUTO_INCREMENT,
    idProductInfo BIGINT NOT NULL,
    user_id INT DEFAULT NULL,
    action VARCHAR(64) NOT NULL,
    changed_by VARCHAR(255) DEFAULT NULL,
    changed_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
    old_data JSON DEFAULT NULL,
    new_data JSON DEFAULT NULL,
    PRIMARY KEY (audit_id),
    KEY idx_productinventory_audit_product (idProductInfo),
    KEY idx_productinventory_audit_user (user_id),
    CONSTRAINT fk_productinventory_audit_user
        FOREIGN KEY (user_id)
        REFERENCES users (id)
        ON DELETE SET NULL
        ON UPDATE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

-- Existing shared stock cannot be divided reliably among linked set products.
-- Give legacy non-container stock to the smallest-multiplier product (normally
-- the single) and initialize active container stages from their actual lines.
INSERT IGNORE INTO ProductInventory (
    idProductInfo,
    reserved_usa,
    GlobalUSA,
    Amazon,
    Zapfilment,
    outbound,
    printed_usa
)
SELECT
    p.idProductInfo,
    CASE
        WHEN active_group.inventory_item_id IS NOT NULL THEN COALESCE(active.reserved_usa, 0)
        WHEN p.idProductInfo = owner.idProductInfo
            THEN FLOOR(COALESCE(i.reserved_usa, 0) / owner.inventory_multiplier)
        ELSE 0
    END AS reserved_usa,
    CASE
        WHEN p.idProductInfo = owner.idProductInfo
            THEN FLOOR(COALESCE(i.GlobalUSA, 0) / owner.inventory_multiplier)
        ELSE 0
    END AS GlobalUSA,
    CASE
        WHEN p.idProductInfo = owner.idProductInfo
            THEN FLOOR(COALESCE(i.Amazon, 0) / owner.inventory_multiplier)
        ELSE 0
    END AS Amazon,
    CASE
        WHEN p.idProductInfo = owner.idProductInfo
            THEN FLOOR(COALESCE(i.Zapfilment, 0) / owner.inventory_multiplier)
        ELSE 0
    END AS Zapfilment,
    CASE
        WHEN active_group.inventory_item_id IS NOT NULL THEN COALESCE(active.outbound, 0)
        WHEN p.idProductInfo = owner.idProductInfo
            THEN FLOOR(COALESCE(i.outbound, 0) / owner.inventory_multiplier)
        ELSE 0
    END AS outbound,
    CASE
        WHEN active_group.inventory_item_id IS NOT NULL THEN COALESCE(active.printed_usa, 0)
        WHEN p.idProductInfo = owner.idProductInfo
            THEN FLOOR(COALESCE(i.printed_usa, 0) / owner.inventory_multiplier)
        ELSE 0
    END AS printed_usa
FROM ProductInfo p
JOIN Inventory i ON i.inventory_item_id = p.inventory_item_id
JOIN (
    SELECT p1.inventory_item_id, p1.idProductInfo,
           GREATEST(COALESCE(p1.inventory_multiplier, 1), 1) AS inventory_multiplier
    FROM ProductInfo p1
    LEFT JOIN ProductInfo better
        ON better.inventory_item_id = p1.inventory_item_id
       AND (
            GREATEST(COALESCE(better.inventory_multiplier, 1), 1)
                < GREATEST(COALESCE(p1.inventory_multiplier, 1), 1)
            OR (
                GREATEST(COALESCE(better.inventory_multiplier, 1), 1)
                    = GREATEST(COALESCE(p1.inventory_multiplier, 1), 1)
                AND better.idProductInfo < p1.idProductInfo
            )
       )
    WHERE better.idProductInfo IS NULL
) owner ON owner.inventory_item_id = p.inventory_item_id
LEFT JOIN (
    SELECT
        l.idProductInfo,
        SUM(CASE
            WHEN u.shipping_status = 'not_shipped' AND COALESCE(l.printed, 0) = 0
                THEN CASE
                    WHEN l.mixed_box_id IS NOT NULL
                        THEN GREATEST(COALESCE(l.items, 0), 0) * GREATEST(COALESCE(m.cartons, 0), 0)
                    ELSE GREATEST(COALESCE(l.items, 0), 0)
                END
            ELSE 0
        END) AS reserved_usa,
        SUM(CASE
            WHEN u.shipping_status = 'not_shipped' AND COALESCE(l.printed, 0) = 1
                THEN CASE
                    WHEN l.mixed_box_id IS NOT NULL
                        THEN GREATEST(COALESCE(l.items, 0), 0) * GREATEST(COALESCE(m.cartons, 0), 0)
                    ELSE GREATEST(COALESCE(l.items, 0), 0)
                END
            ELSE 0
        END) AS printed_usa,
        SUM(CASE
            WHEN u.shipping_status = 'outbound'
                THEN CASE
                    WHEN l.mixed_box_id IS NOT NULL
                        THEN GREATEST(COALESCE(l.items, 0), 0) * GREATEST(COALESCE(m.cartons, 0), 0)
                    ELSE GREATEST(COALESCE(l.items, 0), 0)
                END
            ELSE 0
        END) AS outbound
    FROM container_upload_lines l
    JOIN container_uploads u ON u.upload_id = l.upload_id
    LEFT JOIN container_mixed_boxes m ON m.mixed_box_id = l.mixed_box_id
    WHERE u.shipping_status IN ('not_shipped', 'outbound')
    GROUP BY l.idProductInfo
) active ON active.idProductInfo = p.idProductInfo
LEFT JOIN (
    SELECT DISTINCT p2.inventory_item_id
    FROM container_upload_lines l2
    JOIN container_uploads u2 ON u2.upload_id = l2.upload_id
    JOIN ProductInfo p2 ON p2.idProductInfo = l2.idProductInfo
    WHERE u2.shipping_status IN ('not_shipped', 'outbound')
) active_group ON active_group.inventory_item_id = p.inventory_item_id;
