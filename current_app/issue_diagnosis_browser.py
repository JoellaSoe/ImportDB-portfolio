"""Browser evidence collection for the desktop issue diagnosis worker."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import unicodedata
from typing import Any, Callable, Literal
from urllib.parse import quote

from pydantic import BaseModel, Field
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

from issue_diagnosis import (
    MARKETPLACE_BY_ID,
    MODEL,
    _asin_for_marketplace,
    json_safe,
)
from scrape_policy_compliance import (
    MARKETPLACES,
    NA_MARKETPLACE_CODES,
    authentication_required,
    build_driver,
    current_marketplace_name,
    default_profile_dir,
    marketplace_name_matches,
    marketplace_picker_required,
    switch_marketplace,
    verify_marketplace_selection,
)


MARKETPLACE_SELECTION_ATTEMPTS = 3
PAGE_SETTLE_SECONDS = 5
MARKETPLACE_SETTLE_SECONDS = 5
BETWEEN_MARKETPLACES_SECONDS = 5
MAX_DIAGNOSTIC_STEPS = 12
NAVIGATION_MODEL = MODEL
MAX_DIAGNOSIS_SCREENSHOTS = 8
RETAIL_DOMAIN_BY_CODE = {
    "ES": "amazon.es",
    "UK": "amazon.co.uk",
    "FR": "amazon.fr",
    "BE": "amazon.com.be",
    "NL": "amazon.nl",
    "DE": "amazon.de",
    "IT": "amazon.it",
    "SE": "amazon.se",
    "PL": "amazon.pl",
    "TR": "amazon.com.tr",
    "CA": "amazon.ca",
    "US": "amazon.com",
    "MX": "amazon.com.mx",
}
SELLER_MARKETPLACE_BY_ID = {row["id"]: row for row in MARKETPLACES}
SELLER_MARKETPLACE_BY_CODE = {row["code"]: row for row in MARKETPLACES}

DEEP_VISIBLE_TEXT_SCRIPT = r"""
function roots(root) {
  const found = [root];
  for (const node of root.querySelectorAll("*")) {
    if (node.shadowRoot) found.push(...roots(node.shadowRoot));
  }
  return found;
}
const chunks = [];
for (const root of roots(document)) {
  for (const element of root.querySelectorAll("body, main, [role='main'], table, [role='row']")) {
    if (!element.getClientRects().length) continue;
    const style = getComputedStyle(element);
    if (style.display === "none" || style.visibility === "hidden") continue;
    const text = (element.innerText || element.textContent || "").replace(/\s+/g, " ").trim();
    if (text) chunks.push(text);
  }
}
return [...new Set(chunks)].join("\n").slice(0, 50000);
"""

CUSTOMER_PAGE_SCRIPT = r"""
function text(selector) {
  const element = document.querySelector(selector);
  return element ? (element.innerText || element.textContent || "").replace(/\s+/g, " ").trim() : "";
}
function images() {
  const found = [];
  for (const element of document.querySelectorAll("#landingImage, #altImages img, [data-a-image-name] img")) {
    const url = element.currentSrc || element.src || element.getAttribute("data-old-hires") || "";
    if (url && !found.includes(url)) found.push(url);
  }
  return found.slice(0, 20);
}
return {
  title: text("#productTitle"),
  bullets: text("#feature-bullets"),
  description: text("#productDescription, #aplus"),
  availability: text("#availability"),
  byline: text("#bylineInfo"),
  price: text("#corePrice_feature_div, #priceblock_ourprice"),
  details: text("#productDetails_feature_div, #detailBullets_feature_div"),
  images: images(),
  visible_text: (document.body && document.body.innerText || "").replace(/\s+/g, " ").trim().slice(0, 50000)
};
"""

FIND_INVENTORY_SEARCH_INPUT_SCRIPT = r"""
function roots(root) {
  const found = [root];
  for (const node of root.querySelectorAll("*")) {
    if (node.shadowRoot) found.push(...roots(node.shadowRoot));
  }
  return found;
}
for (const root of roots(document)) {
  for (const input of root.querySelectorAll("input")) {
    const placeholder = (input.getAttribute("placeholder") || "").toLowerCase();
    if (placeholder.includes("asin") && placeholder.includes("sku")) return input;
  }
}
return null;
"""

FIND_INVENTORY_SEARCH_BUTTON_SCRIPT = r"""
const input = arguments[0];
const host = input && input.getRootNode && input.getRootNode().host;
const group = host && host.closest("kat-input-group");
return group && group.querySelector('div[class*="searchButton"]');
"""

DISCOVER_DIAGNOSTIC_CONTROLS_SCRIPT = r"""
const asin = String(arguments[0] || "").toUpperCase();
const preferPanel = Boolean(arguments[1]);

function roots(root) {
  const found = [root];
  for (const node of root.querySelectorAll("*")) {
    if (node.shadowRoot) found.push(...roots(node.shadowRoot));
  }
  return found;
}
function visible(element) {
  if (!element || !element.getClientRects().length) return false;
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}
function label(element) {
  const values = [
    element.innerText,
    element.textContent,
    element.getAttribute("aria-label"),
    element.getAttribute("title"),
  ].filter(Boolean).map(value => String(value).replace(/\s+/g, " ").trim())
    .filter(Boolean);
  return [...new Set(values)].join(" ");
}
function composedParent(element) {
  if (element.parentElement) return element.parentElement;
  const root = element.getRootNode ? element.getRootNode() : null;
  return root && root.host ? root.host : null;
}
function composedContains(container, element) {
  let current = element;
  while (current) {
    if (current === container) return true;
    current = composedParent(current);
  }
  return false;
}
function targetContext(element) {
  let current = element;
  for (let depth = 0; current && depth < 12; depth += 1) {
    const text = (current.innerText || current.textContent || "")
      .replace(/\s+/g, " ").trim();
    const broadContainer = ["HTML", "BODY", "MAIN"].includes(current.tagName);
    if (
      asin && !broadContainer && text.toUpperCase().includes(asin)
      && text.length <= 6000
    ) {
      return text.slice(0, 6000);
    }
    current = composedParent(current);
  }
  return "";
}

const panelSelectors = [
  "[role='dialog']", "aside", "kat-drawer", "[class*='drawer']",
  "[class*='Drawer']", "[class*='side-panel']", "[class*='SidePanel']",
  "[class*='sheet']", "[class*='Sheet']"
];
const panels = roots(document).flatMap(root =>
  panelSelectors.flatMap(selector => [...root.querySelectorAll(selector)])
).filter(visible);
const panel = panels.sort((left, right) => {
  const leftLength = (left.innerText || left.textContent || "").length;
  const rightLength = (right.innerText || right.textContent || "").length;
  return rightLength - leftLength;
})[0] || null;
const scope = preferPanel && panel ? panel : document;
const elements = roots(scope).flatMap(root => [
  ...root.querySelectorAll("a[href], button, [role='button']")
]);
const seen = new Set();
const ordinals = new Map();
const controls = [];
for (const element of elements) {
  if (seen.has(element) || !visible(element)) continue;
  seen.add(element);
  const text = label(element);
  if (!text || text.length > 500) continue;
  const context = targetContext(element);
  const ordinalKey = `${text.toLowerCase()}|${element.href || element.getAttribute("href") || ""}`;
  const ordinal = ordinals.get(ordinalKey) || 0;
  ordinals.set(ordinalKey, ordinal + 1);
  controls.push({
    element,
    label: text,
    href: element.href || element.getAttribute("href") || "",
    tag: element.tagName,
    role: element.getAttribute("role") || "",
    in_target_context: Boolean(context),
    context,
    in_panel: Boolean(panel && composedContains(panel, element)),
    ordinal,
  });
}
return controls.slice(0, 400);
"""

ACTIVE_DIAGNOSTIC_PANEL_SCRIPT = r"""
function roots(root) {
  const found = [root];
  for (const node of root.querySelectorAll("*")) {
    if (node.shadowRoot) found.push(...roots(node.shadowRoot));
  }
  return found;
}
function visible(element) {
  if (!element || !element.getClientRects().length) return false;
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}
const selectors = [
  "[role='dialog']", "aside", "kat-drawer", "[class*='drawer']",
  "[class*='Drawer']", "[class*='side-panel']", "[class*='SidePanel']",
  "[class*='sheet']", "[class*='Sheet']"
];
const panels = roots(document).flatMap(root =>
  selectors.flatMap(selector => [...root.querySelectorAll(selector)])
).filter(visible);
const panel = panels.sort((left, right) => {
  const leftLength = (left.innerText || left.textContent || "").length;
  const rightLength = (right.innerText || right.textContent || "").length;
  return rightLength - leftLength;
})[0] || null;
if (!panel) return {present: false, text: ""};
return {
  present: true,
  text: (panel.innerText || panel.textContent || "")
    .replace(/\s+/g, " ").trim().slice(0, 50000)
};
"""

UNSAFE_CONTROL_TERMS = (
    "save", "speichern", "opslaan", "enregistrer", "guardar",
    "submit", "absenden", "indienen", "soumettre", "enviar",
    "delete", "loschen", "verwijderen", "supprimer", "eliminar",
    "activate", "aktivieren", "activeren", "activer", "activar",
    "relist", "opnieuw aanbieden",
    "replenish", "bestand auffullen", "voorraad aanvullen",
    "acknowledge", "bestatigen", "bevestigen",
    "confirm", "bevestig", "confirmer", "confirmar",
    "send inventory", "calculate revenue", "reference price",
    "business price", "open drop-down", "feedback", "product tour",
    "add product", "add a variation", "manage advertising",
    "close", "cancel",
)
UNSAFE_HREF_TERMS = (
    "action=send", "/promotions/", "/pricing/", "/cm?", "/delete",
    "/dp/", "/skucentral", "/performance/dashboard",
)
DIAGNOSTIC_BRANCH_TERMS = (
    "review blocked reason",
    "review inactive reason",
    "address listing violation",
    "address policy violation",
    "product safety violation",
    "manufacturer information",
    "manufacturer contact details",
    "responsible person",
    "warning and safety",
    "product documents",
    "warning and safety images",
    "view other issues",
)
BACK_CONTROL_LABELS = (
    "back",
    "terug",
    "zuruck",
    "retour",
    "atras",
    "indietro",
    "wstecz",
    "tillbaka",
)

GPSR_REQUIREMENT_PATTERNS = {
    "manufacturer_contact_details": (
        r"\bmust provide manufacturer information\b",
        r"\bprovide manufacturer information to comply\b",
        r"\bmanufacturer contact details\b",
        r"\bgpsr\s+manufacturer contact details\b",
        r"\bvapv\s+contactgegevens (?:van de )?fabrikant\b",
        r"\bcontactgegevens (?:van de )?fabrikant\b",
        r"\bkontaktinformationen des herstellers\b",
        r"\bherstellerinformationen\b",
        r"\bcoordonnees du fabricant\b",
        r"\bdonnees de contact du fabricant\b",
        r"\bdatos de contacto del fabricante\b",
        r"\binformacion del fabricante\b",
        r"\bdane kontaktowe producenta\b",
        r"\btillverkarens kontaktuppgifter\b",
        r"\binformazioni di contatto del fabbricante\b",
    ),
    "responsible_person_contact_details": (
        r"\bmust provide responsible person (?:information|contact details)\b",
        r"\bresponsible person contact details\b",
        r"\bgpsr\s+responsible person contact details\b",
        r"\bvapv\s+contactgegevens (?:van de )?verantwoordelijke persoon\b",
        r"\bcontactgegevens (?:van de )?verantwoordelijke persoon\b",
        r"\bkontaktinformationen der verantwortlichen person\b",
        r"\bcoordonnees de la personne responsable\b",
        r"\bdonnees de contact de la personne responsable\b",
        r"\bdatos de contacto de la persona responsable\b",
        r"\bdane kontaktowe osoby odpowiedzialnej\b",
        r"\bkontaktuppgifter for ansvarig person\b",
        r"\binformazioni di contatto della persona responsabile\b",
    ),
    "warning_and_safety_information": (
        r"\bmust provide warning and safety information\b",
        r"\bprovide warning and safety information to comply\b",
        r"\bgpsr\s+warning and safety information\b",
        r"\bgpsr\s+waarschuwing en veiligheidsinformatie\b",
        r"\bvapv\s+waarschuwings? en veiligheidsinformatie\b",
        r"\bwaarschuwings? en veiligheidsinformatie\b",
        r"\bwarn und sicherheits(?:hinweise|informationen)\b",
        r"\bavertissements et informations de securite\b",
        r"\badvertencias e informacion de seguridad\b",
        r"\bostrzezenia i informacje dotyczace bezpieczenstwa\b",
        r"\bvarnings- och sakerhetsinformation\b",
        r"\bavvertenze e informazioni sulla sicurezza\b",
    ),
}
GPSR_REQUIREMENT_LABELS = {
    "manufacturer_contact_details": "Manufacturer contact details",
    "responsible_person_contact_details": "Responsible Person contact details",
    "warning_and_safety_information": "Warning and safety information",
}


class BrowserNavigationDecision(BaseModel):
    action: Literal["click", "stop"]
    control_id: int | None = Field(default=None)
    reason: str
    page_finding: str = ""


def _normalize_control_label(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    without_marks = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return re.sub(r"[^a-z0-9]+", " ", without_marks).strip()


def diagnostic_control_is_branch(control: dict[str, Any]) -> bool:
    label = _normalize_control_label(control.get("label") or "")
    return any(
        _normalize_control_label(term) in label for term in DIAGNOSTIC_BRANCH_TERMS
    )


def diagnostic_control_is_back(control: dict[str, Any]) -> bool:
    label = _normalize_control_label(control.get("label") or "")
    return label in {
        _normalize_control_label(value) for value in BACK_CONTROL_LABELS
    }


def normalized_gpsr_requirements(*texts: str) -> list[dict[str, Any]]:
    """Normalize multilingual GPSR/VAPV labels without relying on the final AI."""
    normalized_sources = []
    for text in texts:
        value = str(text or "").strip()
        if not value:
            continue
        normalized_sources.append((_normalize_control_label(value), value))
    found = []
    for requirement_type, patterns in GPSR_REQUIREMENT_PATTERNS.items():
        matched = []
        evidence = ""
        for normalized, original in normalized_sources:
            for pattern in patterns:
                match = re.search(pattern, normalized)
                if not match:
                    continue
                phrase = match.group(0)
                if phrase not in matched:
                    matched.append(phrase)
                if not evidence:
                    start = max(0, match.start() - 180)
                    end = min(len(normalized), match.end() + 260)
                    evidence = normalized[start:end].strip()
        if matched:
            found.append(
                {
                    "type": requirement_type,
                    "label": GPSR_REQUIREMENT_LABELS[requirement_type],
                    "matched_terms": matched,
                    "evidence": evidence,
                }
            )
    return found


def _attach_normalized_gpsr_requirements(seller_central: dict[str, Any]):
    exploration = seller_central.get("diagnostic_exploration") or {}
    texts = [str(seller_central.get("visible_text") or "")]
    for label in exploration.get("initial_listing_controls") or []:
        texts.append(str(label or ""))
    for step in exploration.get("steps") or []:
        texts.extend(
            (
                str(step.get("source_context") or ""),
                str(step.get("active_panel_text") or ""),
                str(step.get("visible_text") or ""),
                str(step.get("ai_page_finding") or ""),
            )
        )
    seller_central["normalized_gpsr_requirements"] = normalized_gpsr_requirements(
        *texts
    )


def prioritize_marketplace_screenshots(
    screenshots: list[dict[str, str]],
    marketplace_codes: list[str],
    limit: int = MAX_DIAGNOSIS_SCREENSHOTS,
) -> list[dict[str, str]]:
    """Reserve a representative diagnostic screenshot for every marketplace."""
    selected = []
    selected_ids = set()
    for code in marketplace_codes:
        prefix = f"{str(code).strip().upper()} "
        matching = [
            item
            for item in screenshots
            if str(item.get("label") or "").upper().startswith(prefix)
        ]
        preferred = next(
            (
                item
                for item in matching
                if "diagnostic step 1" in str(item.get("label") or "").casefold()
            ),
            None,
        )
        preferred = preferred or next(
            (
                item
                for item in matching
                if "diagnostic step" in str(item.get("label") or "").casefold()
            ),
            None,
        )
        preferred = preferred or next(
            (
                item
                for item in matching
                if "seller central manage inventory"
                in str(item.get("label") or "").casefold()
            ),
            None,
        )
        if preferred is not None and id(preferred) not in selected_ids:
            selected.append(preferred)
            selected_ids.add(id(preferred))
        if len(selected) >= limit:
            return selected[:limit]
    for item in screenshots:
        if id(item) in selected_ids:
            continue
        selected.append(item)
        selected_ids.add(id(item))
        if len(selected) >= limit:
            break
    return selected


def navigation_control_is_safe(control: dict[str, Any]) -> bool:
    label = _normalize_control_label(control.get("label") or "")
    href = str(control.get("href") or "").casefold()
    if not label:
        return False
    if any(_normalize_control_label(term) in label for term in UNSAFE_CONTROL_TERMS):
        return False
    if any(term in href for term in UNSAFE_HREF_TERMS):
        return False
    return True


def _ask_ai_for_navigation(
    client,
    *,
    marketplace: dict[str, str],
    asin: str,
    url: str,
    page_title: str,
    panel_text: str,
    visible_text: str,
    candidates: list[dict[str, Any]],
    history: list[dict[str, Any]],
    screenshot_data_url: str,
) -> BrowserNavigationDecision:
    prompt = """
You are navigating Amazon Seller Central only to diagnose why one exact ASIN
is inactive, blocked, suppressed, incomplete, or otherwise problematic.

Choose the next useful read-only navigation control from the numbered candidate
list, or stop when Amazon's concrete reason and requested remedy are known and
all relevant sibling branches have been inspected.

Important:
- Controls already visited in this exact page/panel state are omitted.
- Multiple controls with the same label can represent different simultaneous
  violations. Treat every ordinal as a separate branch and inspect each one.
- Use Back controls to return from a completed branch and inspect siblings.
- Prefer status/next-step links, violation cards, requirements, manufacturer or
  responsible-person information, warning/safety requirements, documents,
  images, approval details, and other Amazon explanations.
- Do not ask to save, submit, activate, relist, replenish, delete, acknowledge,
  edit prices/inventory, or otherwise change Amazon.
- You may only choose a supplied control_id. Never invent selectors or commands.
- If no supplied control is useful, choose stop.
""".strip()
    payload = {
        "marketplace": marketplace["code"],
        "asin": asin,
        "url": url,
        "page_title": page_title,
        "active_panel_text": panel_text[:30000],
        "visible_page_text": visible_text[:30000],
        "available_controls": candidates,
        "navigation_history": [
            {
                "step": item.get("step"),
                "clicked_label": item.get("clicked_label"),
                "page_finding": item.get("ai_page_finding"),
                "active_panel_text": str(item.get("active_panel_text") or "")[:5000],
            }
            for item in history[-10:]
        ],
    }
    content: list[dict[str, Any]] = [
        {
            "type": "input_text",
            "text": json.dumps(json_safe(payload), ensure_ascii=False),
        }
    ]
    if screenshot_data_url:
        content.append({"type": "input_image", "image_url": screenshot_data_url})
    valid_ids = {int(candidate["control_id"]) for candidate in candidates}
    invalid_note = ""
    for _attempt in range(2):
        request_content = list(content)
        if invalid_note:
            request_content.append({"type": "input_text", "text": invalid_note})
        response = client.responses.parse(
            model=NAVIGATION_MODEL,
            input=[
                {"role": "system", "content": [{"type": "input_text", "text": prompt}]},
                {"role": "user", "content": request_content},
            ],
            text_format=BrowserNavigationDecision,
        )
        decision = response.output_parsed
        if decision is None:
            invalid_note = "Return a valid structured navigation decision."
            continue
        if decision.action == "stop" or int(decision.control_id or 0) in valid_ids:
            return decision
        invalid_note = (
            "Your previous click decision did not select a valid supplied control_id. "
            f"Choose exactly one of {sorted(valid_ids)} or choose stop."
        )
    raise RuntimeError("AI repeatedly returned an invalid Seller Central control ID")


def seller_region_entry(marketplace: dict[str, str]) -> dict[str, str]:
    # Match Policy Compliance Collector marketplace_batches(): one Seller
    # Central entry domain per region; countries are selected in the switcher.
    anchor_code = "US" if marketplace["code"] in NA_MARKETPLACE_CODES else "DE"
    return SELLER_MARKETPLACE_BY_CODE[anchor_code]


def seller_inventory_url(region_entry: dict[str, str], asin: str) -> str:
    # Seller Central currently ignores searchTerm on the legacy inventory URL.
    # Open the stable page and submit the ASIN through its visible search control.
    return f"https://{region_entry['domain']}/amazonsell/manage-products"


def customer_product_url(marketplace: dict[str, str], asin: str) -> str:
    domain = RETAIL_DOMAIN_BY_CODE[marketplace["code"]]
    return f"https://www.{domain}/dp/{quote(asin)}"


def _wait_for_document(driver, timeout: int = 40):
    WebDriverWait(driver, timeout).until(
        lambda browser: browser.execute_script("return document.readyState") == "complete"
    )
    # Seller Central is a client-rendered SPA. readyState=complete only means
    # the shell loaded; give its components time to render and hydrate.
    time.sleep(PAGE_SETTLE_SECONDS)


def _page_ready(driver) -> bool:
    try:
        text = driver.execute_script(
            "return (document.body && document.body.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 1000);"
        )
    except WebDriverException:
        return False
    lowered = str(text or "").casefold()
    return len(lowered) > 80 and lowered not in {"loading", "laden"}


def _submit_inventory_search(driver, asin: str, timeout: int = 40):
    search_input = WebDriverWait(driver, timeout).until(
        lambda browser: browser.execute_script(FIND_INVENTORY_SEARCH_INPUT_SCRIPT)
    )
    search_input.click()
    search_input.send_keys(Keys.CONTROL, "a")
    search_input.send_keys(asin)

    search_button = driver.execute_script(
        FIND_INVENTORY_SEARCH_BUTTON_SCRIPT,
        search_input,
    )
    if search_button is None:
        raise RuntimeError("Seller Central inventory search button was not found")
    driver.execute_script("arguments[0].click();", search_button)

    # Amazon keeps the same URL and updates the results asynchronously.
    time.sleep(PAGE_SETTLE_SECONDS)
    WebDriverWait(driver, timeout).until(
        lambda browser: str(
            browser.execute_script(
                "return arguments[0] && arguments[0].value || '';",
                search_input,
            )
            or ""
        ).strip()
        == asin
    )
    time.sleep(PAGE_SETTLE_SECONDS)


def _confirmed_marketplace_name(driver, marketplace: dict[str, str], timeout: int = 30) -> str:
    selected = WebDriverWait(driver, timeout).until(
        lambda browser: (
            name
            if (
                (name := current_marketplace_name(browser, timeout=3))
                and marketplace_name_matches(name, marketplace)
            )
            else False
        )
    )
    verify_marketplace_selection(driver, marketplace, timeout=timeout)
    return str(selected)


def _human_challenge_present(driver, seller_context: bool = True) -> bool:
    try:
        url = driver.current_url.casefold()
        text = driver.execute_script(
            "return (document.body && document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 5000).toLowerCase();"
        )
    except WebDriverException:
        return False
    return (
        authentication_required(driver)
        or (seller_context and marketplace_picker_required(driver))
        or "captcha" in url
        or "enter the characters you see below" in text
        or "type the characters you see in this image" in text
    )


def _wait_for_user(
    driver,
    stop_requested: Callable[[], bool],
    emit: Callable[..., None],
    title: str,
    message: str,
    seller_context: bool = True,
):
    emit("action_required", title=title, message=message)
    while _human_challenge_present(driver, seller_context=seller_context) and not stop_requested():
        time.sleep(2)
    if stop_requested():
        raise RuntimeError("Diagnosis stopped by user")
    _wait_for_document(driver)


def _ensure_seller_marketplace(
    driver,
    region_entry: dict[str, str],
    marketplace: dict[str, str],
    stop_requested: Callable[[], bool],
    emit: Callable[..., None],
):
    emit(
        "log",
        message=(
            f"[{marketplace['code']}] Opening regional Seller Central base "
            f"{region_entry['domain']} before using the marketplace switcher."
        ),
    )
    driver.get(seller_inventory_url(region_entry, ""))
    _wait_for_document(driver)
    if _human_challenge_present(driver, seller_context=True):
        _wait_for_user(
            driver,
            stop_requested,
            emit,
            f"{marketplace['code']} Seller Central needs attention",
            (
                f"Complete Seller Central sign-in or the country picker for "
                f"{marketplace['country']} in Chrome. Diagnosis resumes automatically."
            ),
        )

    try:
        current_name = current_marketplace_name(driver, timeout=10)
    except Exception:
        current_name = ""
    if current_name and marketplace_name_matches(current_name, marketplace):
        emit(
            "log",
            message=(
                f"[{marketplace['code']}] Confirmed Seller Central marketplace: "
                f"{current_name}."
            ),
        )
        time.sleep(MARKETPLACE_SETTLE_SECONDS)
        return

    last_error = None
    for attempt in range(1, MARKETPLACE_SELECTION_ATTEMPTS + 1):
        try:
            switch_marketplace(driver, marketplace, timeout=25)
            current_name = _confirmed_marketplace_name(driver, marketplace, timeout=20)
            emit(
                "log",
                message=(
                    f"[{marketplace['code']}] Confirmed Seller Central marketplace: "
                    f"{current_name}."
                ),
            )
            time.sleep(MARKETPLACE_SETTLE_SECONDS)
            return
        except Exception as exc:
            last_error = exc
            emit(
                "log",
                message=(
                    f"[{marketplace['code']}] Marketplace selection attempt "
                    f"{attempt}/{MARKETPLACE_SELECTION_ATTEMPTS} failed: {exc}"
                ),
            )
            time.sleep(2)

    emit(
        "action_required",
        title=f"Select {marketplace['country']} in Seller Central",
        message=(
            f"Automatic marketplace selection failed three times. Select "
            f"{marketplace['country']} manually in the open Chrome window. "
            "Diagnosis will detect it and continue."
        ),
    )
    while not stop_requested():
        try:
            current_name = current_marketplace_name(driver, timeout=3)
            if marketplace_name_matches(current_name, marketplace):
                emit(
                    "log",
                    message=(
                        f"[{marketplace['code']}] Confirmed manually selected "
                        f"Seller Central marketplace: {current_name}."
                    ),
                )
                time.sleep(MARKETPLACE_SETTLE_SECONDS)
                return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(
        f"Diagnosis stopped while waiting for {marketplace['country']}: {last_error}"
    )


def _screenshot_input(driver, label: str) -> dict[str, str]:
    png = driver.get_screenshot_as_png()
    return {
        "label": label,
        "data_url": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
    }


def _explore_listing_diagnostics(
    driver,
    client,
    marketplace: dict[str, str],
    asin: str,
    stop_requested: Callable[[], bool],
    emit: Callable[..., None],
    screenshots: list[dict[str, str]],
) -> dict[str, Any]:
    steps = []
    discovered_labels = []
    visited_controls = set()
    original_handles = set(driver.window_handles)
    original_handle = driver.current_window_handle
    diagnostic_step = 0
    navigation_decisions = []
    pending_branches: dict[str, set[tuple[Any, ...]]] = {}
    parent_states: list[str] = []

    def click_and_settle(control: dict[str, Any]):
        previous_handles = set(driver.window_handles)
        element = control.get("element")
        if element is None:
            raise RuntimeError("Seller Central diagnostic control disappeared")
        try:
            element.click()
        except WebDriverException:
            driver.execute_script("arguments[0].click();", element)
        time.sleep(PAGE_SETTLE_SECONDS)
        new_handles = [
            handle for handle in driver.window_handles if handle not in previous_handles
        ]
        if new_handles:
            driver.switch_to.window(new_handles[-1])
        _wait_for_document(driver)

    while diagnostic_step < MAX_DIAGNOSTIC_STEPS:
        if stop_requested():
            raise RuntimeError("Diagnosis stopped by user")
        panel_state = driver.execute_script(ACTIVE_DIAGNOSTIC_PANEL_SCRIPT) or {}
        panel_present = bool(panel_state.get("present"))
        state_material = (
            str(panel_state.get("text") or "")
            if panel_present
            else f"{driver.current_url}|{asin}|listing-row"
        )
        state_key = hashlib.sha256(
            _normalize_control_label(state_material).encode("utf-8")
        ).hexdigest()
        controls = driver.execute_script(
            DISCOVER_DIAGNOSTIC_CONTROLS_SCRIPT,
            asin,
            panel_present or diagnostic_step > 0,
        ) or []
        if diagnostic_step == 0:
            discovered_labels = [
                str(control.get("label") or "")
                for control in controls
                if control.get("in_target_context")
            ][:30]

        current_url = str(driver.current_url or "")
        panel_available = any(control.get("in_panel") for control in controls)
        require_target_context = diagnostic_step == 0 or (
            "/manage-products" in current_url and not panel_available
        )
        available = []
        for control in controls:
            signature = (
                state_key,
                _normalize_control_label(control.get("label") or ""),
                str(control.get("href") or ""),
                int(control.get("ordinal") or 0),
            )
            if signature in visited_controls:
                continue
            if not navigation_control_is_safe(control):
                continue
            if require_target_context and not control.get("in_target_context"):
                continue
            if panel_present and not control.get("in_panel"):
                continue
            available.append((control, signature))
        if not available:
            break

        state_pending = pending_branches.setdefault(state_key, set())
        state_pending.update(
            signature
            for control, signature in available
            if diagnostic_control_is_branch(control)
        )
        state_pending.difference_update(visited_controls)

        public_candidates = []
        by_id = {}
        for control_id, (control, signature) in enumerate(available[:80], start=1):
            by_id[control_id] = (control, signature)
            public_candidates.append(
                {
                    "control_id": control_id,
                    "label": str(control.get("label") or ""),
                    "href": str(control.get("href") or ""),
                    "tag": str(control.get("tag") or ""),
                    "role": str(control.get("role") or ""),
                    "ordinal": int(control.get("ordinal") or 0),
                    "in_panel": bool(control.get("in_panel")),
                    "in_target_context": bool(control.get("in_target_context")),
                    "surrounding_context": str(control.get("context") or "")[:2500],
                }
            )
        visible_before = driver.execute_script(DEEP_VISIBLE_TEXT_SCRIPT)
        decision_screenshot = _screenshot_input(
            driver,
            f"{marketplace['code']} AI navigation decision for {asin}",
        )
        decision = _ask_ai_for_navigation(
            client,
            marketplace=marketplace,
            asin=asin,
            url=current_url,
            page_title=driver.title,
            panel_text=str(panel_state.get("text") or ""),
            visible_text=visible_before,
            candidates=public_candidates,
            history=steps,
            screenshot_data_url=decision_screenshot["data_url"],
        )
        decision_record = decision.model_dump()
        emit(
            "log",
            message=(
                f"[{marketplace['code']}] AI navigation: {decision.action} — "
                f"{decision.reason}"
            ),
        )
        selected = None
        controller_override = ""
        if decision.action == "stop":
            pending_here = [
                (control, signature)
                for control, signature in available
                if signature in state_pending
            ]
            if pending_here:
                selected = pending_here[0]
                controller_override = (
                    "Continued because an unvisited diagnostic violation branch "
                    "remained on the current panel."
                )
            elif any(pending_branches.get(key) for key in parent_states):
                back = next(
                    (
                        (control, signature)
                        for control, signature in available
                        if diagnostic_control_is_back(control)
                    ),
                    None,
                )
                if back:
                    selected = back
                    controller_override = (
                        "Returned to the parent panel because it still contained "
                        "an unvisited sibling violation."
                    )
            if selected is None:
                navigation_decisions.append(decision_record)
                break
            emit(
                "log",
                message=f"[{marketplace['code']}] {controller_override}",
            )
            decision_record["controller_override"] = controller_override
        else:
            selected = by_id.get(int(decision.control_id or 0))
            if (
                selected is not None
                and diagnostic_control_is_back(selected[0])
            ):
                pending_here = [
                    (control, signature)
                    for control, signature in available
                    if signature in state_pending
                ]
                if pending_here:
                    selected = pending_here[0]
                    controller_override = (
                        "Inspected the remaining diagnostic branch before leaving "
                        "the current panel."
                    )
                    decision_record["controller_override"] = controller_override
                    emit(
                        "log",
                        message=f"[{marketplace['code']}] {controller_override}",
                    )
        navigation_decisions.append(decision_record)
        if selected is None:
            emit(
                "log",
                message=(
                    f"[{marketplace['code']}] AI selected an unavailable control; "
                    "stopping diagnostic navigation safely."
                ),
            )
            break

        control, signature = selected
        decision_record["actual_control_label"] = str(
            control.get("label") or ""
        ).strip()
        decision_record["actual_control_ordinal"] = int(
            control.get("ordinal") or 0
        )
        visited_controls.add(signature)
        state_pending.discard(signature)
        if diagnostic_control_is_branch(control) and state_pending:
            if state_key not in parent_states:
                parent_states.append(state_key)
        if state_key in parent_states and not state_pending:
            parent_states = [key for key in parent_states if key != state_key]
        diagnostic_step += 1
        label = str(control.get("label") or "").strip()
        previous_url = str(driver.current_url or "")
        emit(
            "log",
            message=(
                f"[{marketplace['code']}] Diagnostic step {diagnostic_step}: "
                f"opening {label!r}."
            ),
        )

        click_and_settle(control)
        if _human_challenge_present(driver, seller_context=True):
            _wait_for_user(
                driver,
                stop_requested,
                emit,
                f"{marketplace['code']} diagnostic page needs attention",
                "Complete the visible Seller Central step. Diagnosis resumes automatically.",
            )

        visible_text = driver.execute_script(DEEP_VISIBLE_TEXT_SCRIPT)
        resulting_panel = driver.execute_script(ACTIVE_DIAGNOSTIC_PANEL_SCRIPT) or {}
        step = {
            "step": diagnostic_step,
            "clicked_label": label,
            "clicked_href": str(control.get("href") or ""),
            "control_ordinal": int(control.get("ordinal") or 0),
            "source_context": str(control.get("context") or "")[:6000],
            "ai_reason": decision.reason,
            "ai_page_finding": decision.page_finding,
            "url_before": previous_url,
            "url_after": str(driver.current_url or ""),
            "page_title": driver.title,
            "active_panel_text": str(resulting_panel.get("text") or ""),
            "visible_text": visible_text,
        }
        steps.append(step)
        if len(screenshots) < 8:
            screenshots.append(
                _screenshot_input(
                    driver,
                    (
                        f"{marketplace['code']} Seller Central diagnostic step "
                        f"{diagnostic_step} for {asin}: {label}"
                    ),
                )
            )

    for handle in list(driver.window_handles):
        if handle not in original_handles:
            try:
                driver.switch_to.window(handle)
                driver.close()
            except WebDriverException:
                pass
    if original_handle in driver.window_handles:
        driver.switch_to.window(original_handle)

    return {
        "initial_listing_controls": discovered_labels,
        "steps": steps,
        "max_steps": MAX_DIAGNOSTIC_STEPS,
        "navigation_model": NAVIGATION_MODEL,
        "navigation_decisions": navigation_decisions,
        "read_only_guard": (
            "Only diagnostic navigation controls were eligible. Save, submit, "
            "activate, relist, replenish, delete, acknowledge, pricing, inventory, "
            "and other state-changing controls were excluded."
        ),
    }


def collect_browser_evidence(
    driver,
    client,
    evidence: dict[str, Any],
    stop_requested: Callable[[], bool],
    emit: Callable[..., None],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    browser_rows = []
    screenshots = []
    issue = evidence["issue"]

    for marketplace_id in evidence.get("candidate_marketplace_ids") or []:
        if stop_requested():
            raise RuntimeError("Diagnosis stopped by user")
        marketplace = SELLER_MARKETPLACE_BY_ID.get(marketplace_id)
        if not marketplace:
            continue
        region_entry = seller_region_entry(marketplace)
        asin = _asin_for_marketplace(issue, marketplace_id)
        if not asin:
            continue

        emit(
            "log",
            message=(
                f"[{marketplace['code']}] Inspecting Seller Central and the "
                f"customer page for {asin}."
            ),
        )
        row: dict[str, Any] = {
            "marketplace": MARKETPLACE_BY_ID[marketplace_id],
            "asin": asin,
            "seller_central": {},
            "customer_page": {},
            "errors": [],
        }

        try:
            _ensure_seller_marketplace(
                driver,
                region_entry,
                marketplace,
                stop_requested,
                emit,
            )
            inventory_url = seller_inventory_url(region_entry, asin)
            emit(
                "log",
                message=(
                    f"[{marketplace['code']}] Opening Manage All Inventory on "
                    f"{region_entry['domain']} after switcher selection."
                ),
            )
            driver.get(inventory_url)
            _wait_for_document(driver)
            if _human_challenge_present(driver, seller_context=True):
                _wait_for_user(
                    driver,
                    stop_requested,
                    emit,
                    "Seller Central needs attention",
                    "Complete the visible Seller Central step. Diagnosis resumes automatically.",
                )
            selected = _confirmed_marketplace_name(driver, marketplace, timeout=30)
            emit(
                "log",
                message=(
                    f"[{marketplace['code']}] Marketplace still confirmed after "
                    f"page load: {selected}."
                ),
            )
            time.sleep(MARKETPLACE_SETTLE_SECONDS)
            emit(
                "log",
                message=f"[{marketplace['code']}] Searching inventory for ASIN {asin}.",
            )
            _submit_inventory_search(driver, asin)
            try:
                WebDriverWait(driver, 30).until(_page_ready)
            except TimeoutException:
                pass
            seller_text = driver.execute_script(DEEP_VISIBLE_TEXT_SCRIPT)
            row["seller_central"] = {
                "url": driver.current_url,
                "title": driver.title,
                "search_term": asin,
                "search_submitted": True,
                "visible_text": seller_text,
            }
            screenshots.append(
                _screenshot_input(
                    driver,
                    f"{marketplace['code']} Seller Central Manage Inventory for {asin}",
                )
            )
            row["seller_central"]["diagnostic_exploration"] = (
                _explore_listing_diagnostics(
                    driver,
                    client,
                    marketplace,
                    asin,
                    stop_requested,
                    emit,
                    screenshots,
                )
            )
        except Exception as exc:
            row["errors"].append(f"Seller Central: {exc}")

        if row["seller_central"]:
            _attach_normalized_gpsr_requirements(row["seller_central"])

        try:
            retail_url = customer_product_url(marketplace, asin)
            emit(
                "log",
                message=(
                    f"[{marketplace['code']}] Opening customer-facing product page "
                    f"for {asin}."
                ),
            )
            driver.get(retail_url)
            _wait_for_document(driver)
            if _human_challenge_present(driver, seller_context=False):
                _wait_for_user(
                    driver,
                    stop_requested,
                    emit,
                    f"{marketplace['code']} customer page needs attention",
                    (
                        "Complete the visible Amazon verification/cookie step. "
                        "Diagnosis resumes automatically."
                    ),
                    seller_context=False,
                )
            try:
                WebDriverWait(driver, 25).until(_page_ready)
            except TimeoutException:
                pass
            customer = driver.execute_script(CUSTOMER_PAGE_SCRIPT) or {}
            customer["url"] = driver.current_url
            customer["page_title"] = driver.title
            row["customer_page"] = customer
            time.sleep(PAGE_SETTLE_SECONDS)
            screenshots.append(
                _screenshot_input(
                    driver,
                    f"{marketplace['code']} customer-facing product page for {asin}",
                )
            )
        except Exception as exc:
            row["errors"].append(f"Customer page: {exc}")

        browser_rows.append(row)
        emit(
            "log",
            message=(
                f"[{marketplace['code']}] Evidence captured. Waiting before "
                "the next marketplace."
            ),
        )
        time.sleep(BETWEEN_MARKETPLACES_SECONDS)

    evidence["browser_observations"] = json_safe(browser_rows)
    evidence["evidence_priority"] = (
        "Rendered Seller Central and customer-facing browser observations are primary. "
        "Database/SP-API-derived data is supporting context."
    )
    marketplace_codes = [
        str((row.get("marketplace") or {}).get("code") or "")
        for row in browser_rows
    ]
    return evidence, prioritize_marketplace_screenshots(
        screenshots,
        marketplace_codes,
    )


def build_diagnosis_driver():
    return build_driver(default_profile_dir(), False)
