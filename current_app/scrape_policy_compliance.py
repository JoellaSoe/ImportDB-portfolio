"""Collect Seller Central Policy Compliance rows with a user-authenticated Chrome session."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait


MARKETPLACES = (
    {"id": "A1RKKUPIHCS9HS", "country": "Spain", "code": "ES", "domain": "sellercentral.amazon.es"},
    {"id": "A1F83G8C2ARO7P", "country": "United Kingdom", "code": "UK", "domain": "sellercentral.amazon.co.uk"},
    {"id": "A13V1IB3VIYZZH", "country": "France", "code": "FR", "domain": "sellercentral.amazon.fr"},
    {"id": "AMEN7PMS3EDWL", "country": "Belgium", "code": "BE", "domain": "sellercentral.amazon.com.be"},
    {"id": "A1805IZSGTT6HS", "country": "Netherlands", "code": "NL", "domain": "sellercentral.amazon.nl"},
    {"id": "A1PA6795UKMFR9", "country": "Germany", "code": "DE", "domain": "sellercentral.amazon.de"},
    {"id": "APJ6JRA9NG5V4", "country": "Italy", "code": "IT", "domain": "sellercentral.amazon.it"},
    {"id": "A2NODRKZP88ZB9", "country": "Sweden", "code": "SE", "domain": "sellercentral.amazon.se"},
    {"id": "A1C3SOZRARQ6R3", "country": "Poland", "code": "PL", "domain": "sellercentral.amazon.pl"},
    {"id": "A33AVAJ2PDY3EV", "country": "Turkey", "code": "TR", "domain": "sellercentral.amazon.com.tr"},
    {"id": "A2EUQ1WTGCTBG2", "country": "Canada", "code": "CA", "domain": "sellercentral.amazon.ca"},
    {"id": "ATVPDKIKX0DER", "country": "United States of America", "code": "US", "domain": "sellercentral.amazon.com"},
    {"id": "A1AM78C64UM0Y8", "country": "Mexico", "code": "MX", "domain": "sellercentral.amazon.com.mx"},
)

PAGE_PATH = "/performance/account/health/product-policies?t="
ASIN_RE = re.compile(r"\bASIN\s*:?\s*(B[A-Z0-9]{9})\b", re.IGNORECASE)
SKU_RE = re.compile(r"\bSKU:\s*(\S+)", re.IGNORECASE)
DATE_RE = re.compile(r"\b(\d{1,2}\.?\s+[^\W\d_][^\W\d_.'-]{1,14}\.?\s+\d{4})\b", re.UNICODE)
DEADLINE_RE = re.compile(
    r"(?:"
    r"Address issues by|"
    r"Problemen oplossen vóór|"
    r"Probleme beheben bis|"
    r"Résoudre les problèmes avant le|"
    r"Risolvi i problemi entro|"
    r"Resolver problemas antes de|"
    r"Åtgärda problem senast|"
    r"Rozwiąż problemy do|"
    r"Sorunları şu tarihe kadar giderin"
    r")\s+([^)]+)",
    re.IGNORECASE,
)
ENFORCEMENT_RE = re.compile(
    r"\b(Listing removed|Listing at risk of removal(?:\s*\([^)]+\))?)(?=\s|$)",
    re.IGNORECASE,
)
IMPACT_RE = re.compile(r"\b(No impact|Low|Medium|High)\s+View listing\b", re.IGNORECASE)
STATUS_RE = re.compile(
    r"\b(?:Status|Statut|Stato|Estado|Stan|Durum):\s*(.+)$",
    re.IGNORECASE,
)
VIEW_DETAILS_RE = re.compile(
    r"\s+(?:"
    r"View details|Details bekijken|Details anzeigen|Afficher les détails|"
    r"Visualizza dettagli|Ver detalles|Visa information|Wyświetl szczegóły|"
    r"Ayrıntıları görüntüle"
    r")$",
    re.IGNORECASE,
)
LOGIN_MARKERS = ("/ap/signin", "/signin", "/ap/mfa", "/ap/challenge")
NA_MARKETPLACE_CODES = {"CA", "US", "MX"}

EXTRACT_ROWS_SCRIPT = r"""
const selectors = [
  "[data-testid^='ahd-product-policy-table-row']",
  "table tbody tr",
  "[role='rowgroup'] [role='row']",
  "kat-table-row",
  "[data-testid*='row']"
];

function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}

function deepQuery(root, selector) {
  return allRoots(root).flatMap(candidate => [...candidate.querySelectorAll(selector)]);
}

const leafRows = deepQuery(document, ".ahd-product-policy-table-row");
const candidateRows = leafRows.length
  ? leafRows
  : selectors.flatMap(selector => deepQuery(document, selector));
const rows = [];
const seen = new Set();
for (const row of candidateRows) {
    if (seen.has(row)) continue;
    seen.add(row);
    if (row.getClientRects().length === 0 || getComputedStyle(row).visibility === "hidden") continue;
    const text = (row.innerText || "").replace(/\s+/g, " ").trim();
    if (!text) continue;
    const cells = deepQuery(row, "td, [role='cell'], kat-table-cell")
      .map(cell => (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
    const links = deepQuery(row, "a[href]").map(link => ({
      text: (link.innerText || link.textContent || "").replace(/\s+/g, " ").trim(),
      url: link.href
    }));
    const messages = deepQuery(row, ".ahd-pp-messages li, [data-testid*='message']")
      .map(message => (message.innerText || message.textContent || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
    rows.push({text, cells, links, messages: [...new Set(messages)]});
}
return rows;
"""

EXPAND_VISIBLE_DETAILS_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}
function composedClosest(element, selector) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE && current.matches(selector)) return current;
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return null;
}
function isVisible(element) {
  if (!element || element.getClientRects().length === 0) return false;
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}
function isComposedRendered(element) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE) {
      const style = getComputedStyle(current);
      if (style.display === "none" || style.visibility === "hidden") return false;
      if (current.hidden) return false;
    }
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return true;
}
function composedClosest(element, selector) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE && current.matches(selector)) return current;
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return null;
}

let clicked = 0;
for (const root of allRoots(document)) {
  for (const button of root.querySelectorAll(".ahd-accordion__button[role='button'][aria-label='expand']")) {
    if (isVisible(button) && button.dataset.importtoysExpanded !== "true") {
      button.click();
      button.dataset.importtoysExpanded = "true";
      clicked += 1;
    }
  }
  for (const button of root.querySelectorAll("[data-testid='ahd-expander-button'][role='button']")) {
    const row = button.closest("[data-testid^='ahd-product-policy-table-row']") || button.parentElement;
    const messages = row ? row.querySelector(".ahd-pp-messages") : null;
    const detailsVisible = messages && messages.getClientRects().length > 0
      && getComputedStyle(messages).visibility !== "hidden";
    if (!detailsVisible && button.dataset.importtoysExpanded !== "true") {
      button.click();
      button.dataset.importtoysExpanded = "true";
      clicked += 1;
    }
  }
}
return clicked;
"""

LEGACY_CLICK_NEXT_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}

function isVisible(element) {
  if (!element || element.getClientRects().length === 0) return false;
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}
function composedClosest(element, selector) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE && current.matches(selector)) return current;
    if (current.parentElement) {
      current = current.parentElement;
    } else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return null;
}
function isInternalPagination(pagination) {
  return Boolean(composedClosest(
    pagination,
    "kat-pagination[data-testid='ahd-nested-pagination-page-select']"
  ));
}

const paginations = [...new Set(allRoots(document).flatMap(root =>
  [...root.querySelectorAll("nav[aria-label='Pagination']")]
    .filter(pagination => isVisible(pagination) && !isInternalPagination(pagination))
))].sort((left, right) => {
  const pageCountDifference = right.querySelectorAll("li[data-page]").length
    - left.querySelectorAll("li[data-page]").length;
  if (pageCountDifference) return pageCountDifference;
  return right.getBoundingClientRect().bottom - left.getBoundingClientRect().bottom;
});

for (const pagination of paginations) {
  if (!pagination.querySelector("li[aria-current='true'][data-page]")) continue;

  const current = pagination.querySelector("li[aria-current='true'][data-page]");
  const currentPage = current ? Number.parseInt(current.dataset.page, 10) : 0;
  const pageItems = [...pagination.querySelectorAll("li")];
  const currentIndex = pageItems.indexOf(current);
  const hasTrailingEllipsis = pageItems
    .slice(currentIndex + 1)
    .some(item => item.classList.contains("ellipsis"));
  const nextPage = pagination.querySelector(`li[data-page='${currentPage + 1}']`);
  if (!nextPage && !hasTrailingEllipsis) return false;

  const nextArrow = pagination.querySelector("[part='pagination-nav-right']");
  const disabled = nextArrow && (
    nextArrow.getAttribute("aria-disabled") === "true"
    || nextArrow.hasAttribute("disabled")
    || nextArrow.classList.contains("disabled")
  );
  if (nextArrow && !disabled) {
    nextArrow.click();
    return true;
  }

  if (nextPage) {
    nextPage.click();
    return true;
  }
  return false;
}

const nextWords = [
  "next", "weiter", "suivant", "suivante", "siguiente", "successiva",
  "volgende", "następna", "dalej", "nästa", "sonraki", "próximo", "próxima"
];

const candidates = allRoots(document).flatMap(root => [
  ...root.querySelectorAll("button, a, kat-button, [role='button']")
]);
for (const candidate of candidates) {
  const label = [
    candidate.innerText,
    candidate.textContent,
    candidate.getAttribute("aria-label"),
    candidate.getAttribute("title")
  ].filter(Boolean).join(" ").replace(/\s+/g, " ").trim().toLowerCase();
  const disabled = candidate.disabled
    || candidate.getAttribute("aria-disabled") === "true"
    || candidate.hasAttribute("disabled")
    || candidate.classList.contains("disabled");
  if (!disabled && nextWords.some(word => label === word || label.includes(word))) {
    candidate.click();
    return true;
  }
}
return false;
"""

CLICK_NEXT_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}
function isComposedRendered(element) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE) {
      const style = getComputedStyle(current);
      if (style.display === "none" || style.visibility === "hidden" || current.hidden) return false;
    }
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return true;
}
const pagination = allRoots(document)
  .flatMap(root => [...root.querySelectorAll("kat-pagination#ahd-pp-pagination-katal-control")])
  .find(candidate => isComposedRendered(candidate) && candidate.shadowRoot);
if (!pagination) return "missing";
const items = [...pagination.shadowRoot.querySelectorAll("ul.pages > li")];
const current = items.find(item => item.getAttribute("aria-current") === "true");
if (!current) return "missing";
const currentIndex = items.indexOf(current);
const hasFollowingPage = items.slice(currentIndex + 1).some(item =>
  item.hasAttribute("data-page") || item.classList.contains("ellipsis")
);
if (!hasFollowingPage) return "end";
const nextArrow = pagination.shadowRoot
  ? pagination.shadowRoot.querySelector("[part='pagination-nav-right']")
  : null;
if (!nextArrow) return "missing";
nextArrow.click();
return "clicked";
"""

RESET_PRIMARY_SCROLL_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}

const candidates = [document.scrollingElement];
for (const root of allRoots(document)) {
  for (const element of root.querySelectorAll("*")) {
    const style = getComputedStyle(element);
    if (["auto", "scroll"].includes(style.overflowY) && element.scrollHeight > element.clientHeight + 50) {
      candidates.push(element);
    }
  }
}
for (const target of [...new Set(candidates.filter(Boolean))]) target.scrollTop = 0;
window.scrollTo(0, 0);
return candidates.length;
"""

SCROLL_PRIMARY_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}

const candidates = [document.scrollingElement];
for (const root of allRoots(document)) {
  for (const element of root.querySelectorAll("*")) {
    const style = getComputedStyle(element);
    if (["auto", "scroll"].includes(style.overflowY) && element.scrollHeight > element.clientHeight + 50) {
      candidates.push(element);
    }
  }
}
let moved = 0;
for (const target of [...new Set(candidates.filter(Boolean))]) {
  const before = target.scrollTop;
  const increment = Math.max(Math.floor(target.clientHeight * 0.75), 400);
  target.scrollTop = Math.min(before + increment, target.scrollHeight - target.clientHeight);
  if (target.scrollTop > before) moved += 1;
}
return moved;
"""

LEGACY_PAGINATION_STATE_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}
function isVisible(element) {
  if (!element || element.getClientRects().length === 0) return false;
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}
function composedClosest(element, selector) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE && current.matches(selector)) return current;
    if (current.parentElement) {
      current = current.parentElement;
    } else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return null;
}
function isInternalPagination(pagination) {
  return Boolean(composedClosest(
    pagination,
    "kat-pagination[data-testid='ahd-nested-pagination-page-select']"
  ));
}
const paginations = [...new Set(allRoots(document).flatMap(root =>
  [...root.querySelectorAll("nav[aria-label='Pagination']")]
    .filter(pagination => isVisible(pagination) && !isInternalPagination(pagination))
))].sort((left, right) => {
  const pageCountDifference = right.querySelectorAll("li[data-page]").length
    - left.querySelectorAll("li[data-page]").length;
  if (pageCountDifference) return pageCountDifference;
  return right.getBoundingClientRect().bottom - left.getBoundingClientRect().bottom;
});
for (const pagination of paginations) {
  const current = pagination.querySelector("li[aria-current='true'][data-page]");
  if (!current) continue;
  return Number.parseInt(current.dataset.page, 10);
}
return null;
"""

PAGINATION_STATE_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}
function isComposedRendered(element) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE) {
      const style = getComputedStyle(current);
      if (style.display === "none" || style.visibility === "hidden" || current.hidden) return false;
    }
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return true;
}
const pagination = allRoots(document)
  .flatMap(root => [...root.querySelectorAll("kat-pagination#ahd-pp-pagination-katal-control")])
  .find(isComposedRendered);
if (!pagination) return null;
return Number.parseInt(pagination.getAttribute("page") || pagination.page || "", 10);
"""

PAGINATION_DIAGNOSTICS_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}
return [...new Set(allRoots(document).flatMap(root =>
  [...root.querySelectorAll("kat-pagination")]
))].map(pagination => ({
  id: pagination.id || "",
  testid: pagination.getAttribute("data-testid") || "",
  page: pagination.getAttribute("page") || "",
  totalItems: pagination.getAttribute("total-items") || "",
  itemsPerPage: pagination.getAttribute("items-per-page") || ""
}));
"""

INTERNAL_PAGINATORS_SCRIPT = r"""
function allRoots(root) {
  const roots = [root];
  for (const element of root.querySelectorAll("*")) {
    if (element.shadowRoot) roots.push(...allRoots(element.shadowRoot));
  }
  return roots;
}
function deepQuery(root, selector) {
  return allRoots(root).flatMap(candidate => [...candidate.querySelectorAll(selector)]);
}
function isVisible(element) {
  if (!element || element.getClientRects().length === 0) return false;
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}
function isComposedRendered(element) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE) {
      const style = getComputedStyle(current);
      if (style.display === "none" || style.visibility === "hidden") return false;
      if (current.hidden) return false;
    }
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return true;
}
function composedClosest(element, selector) {
  let current = element;
  while (current) {
    if (current.nodeType === Node.ELEMENT_NODE && current.matches(selector)) return current;
    if (current.parentElement) current = current.parentElement;
    else {
      const root = current.getRootNode ? current.getRootNode() : null;
      current = root && root.host ? root.host : null;
    }
  }
  return null;
}
const paginations = [...new Set(deepQuery(
  document,
  "kat-pagination[data-testid='ahd-nested-pagination-page-select']"
))].filter(isComposedRendered);
const result = [];
let sequence = 0;
for (const pagination of paginations) {
  const group = composedClosest(
    pagination,
    "[data-testid='ahd-product-policies-table-row']"
  );
  if (!group) continue;
  const current = Number.parseInt(pagination.getAttribute("page") || pagination.page || "1", 10);
  const totalItems = Number.parseInt(
    pagination.getAttribute("total-items") || pagination.totalItems || "0",
    10
  );
  const itemsPerPage = Number.parseInt(
    pagination.getAttribute("items-per-page") || pagination.itemsPerPage || "10",
    10
  );
  const total = itemsPerPage > 0 ? Math.ceil(totalItems / itemsPerPage) : 0;
  if (!group.dataset.importtoysGroupId) {
    group.dataset.importtoysGroupId = `importtoys-group-${Date.now()}-${sequence++}`;
  }
  result.push({
    id: group.dataset.importtoysGroupId,
    groupId: group.dataset.importtoysGroupId,
    current,
    total,
    totalItems,
    itemsPerPage,
    rendered: isComposedRendered(pagination)
  });
}
return result;
"""

SCROLL_INTERNAL_GROUP_SCRIPT = r"""
const groupId = arguments[0];
const selector = `[data-importtoys-group-id='${groupId}']`;
const group = document.querySelector(selector);
if (!group) return false;
group.scrollIntoView({block: "start", inline: "nearest"});
return true;
"""

INTERNAL_PAGINATION_STATE_SCRIPT = r"""
const id = arguments[0];
const group = document.querySelector(`[data-importtoys-group-id='${id}']`);
if (!group) return null;
const pagination = group.querySelector(
  "kat-pagination[data-testid='ahd-nested-pagination-page-select']"
);
if (!pagination) return null;
return Number.parseInt(pagination.getAttribute("page") || pagination.page || "", 10);
"""

CLICK_INTERNAL_PAGE_SCRIPT = r"""
const id = arguments[0];
const group = document.querySelector(`[data-importtoys-group-id='${id}']`);
if (!group) return false;
const pagination = group.querySelector(
  "kat-pagination[data-testid='ahd-nested-pagination-page-select']"
);
if (!pagination) return false;
const nextArrow = pagination.shadowRoot
  ? pagination.shadowRoot.querySelector("[part='pagination-nav-right']")
  : null;
if (nextArrow) {
  nextArrow.click();
  return true;
}
return false;
"""


CLICK_MARKETPLACE_SWITCHER_SCRIPT = r"""
function deepElements(root) {
  const elements = [];
  for (const element of root.querySelectorAll("*")) {
    elements.push(element);
    if (element.shadowRoot) elements.push(...deepElements(element.shadowRoot));
  }
  return elements;
}

function visible(element) {
  if (!element || element.getClientRects().length === 0) return false;
  const style = getComputedStyle(element);
  return style.visibility !== "hidden" && style.display !== "none";
}

function clickable(element) {
  if (element.matches("button, a, [role='button'], [tabindex]")) return element;
  return element.querySelector("button, a, [role='button'], [tabindex]") || element;
}

for (const element of deepElements(document)) {
  const descriptor = [
    element.id,
    element.getAttribute("aria-label"),
    element.getAttribute("data-testid"),
    element.getAttribute("title"),
  ].filter(Boolean).join(" ").toLowerCase();
  if (!(
    descriptor.includes("switch accounts") ||
    descriptor.includes("account-switcher") ||
    descriptor.includes("account_switcher") ||
    descriptor.includes("marketplace-switcher") ||
    descriptor.includes("mkt-switcher")
  )) continue;
  const target = clickable(element);
  if (!visible(target)) continue;
  target.scrollIntoView({block: "center"});
  target.click();
  return {
    tag: target.tagName,
    id: target.id || "",
    label: target.getAttribute("aria-label") || "",
    text: (target.innerText || target.textContent || "").replace(/\s+/g, " ").trim().slice(0, 160),
  };
}
return null;
"""


CLICK_MARKETPLACE_OPTION_SCRIPT = r"""
const marketplaceId = String(arguments[0] || "").toLowerCase();
const normalize = value => String(value || "")
  .normalize("NFKD")
  .replace(/[\u0300-\u036f]/g, "")
  .toLowerCase()
  .replace(/[^a-z0-9]+/g, " ")
  .trim();
const aliases = (arguments[1] || []).map(normalize).filter(Boolean);

function deepElements(root) {
  const elements = [];
  for (const element of root.querySelectorAll("*")) {
    elements.push(element);
    if (element.shadowRoot) elements.push(...deepElements(element.shadowRoot));
  }
  return elements;
}

function visible(element) {
  if (!element || element.getClientRects().length === 0) return false;
  const style = getComputedStyle(element);
  return style.visibility !== "hidden" && style.display !== "none";
}

function descriptor(element) {
  const attributes = [...element.attributes].map(attribute => `${attribute.name}=${attribute.value}`).join(" ");
  const text = (element.innerText || element.textContent || "").replace(/\s+/g, " ").trim();
  return `${attributes} ${text}`.toLowerCase();
}

function clickable(element) {
  return element.closest("a, button, [role='option'], [role='menuitem'], [role='radio'], label, [tabindex]") || element;
}

const visibleElements = deepElements(document).filter(visible);
let match = visibleElements.find(element => descriptor(element).includes(marketplaceId));
if (!match) {
  match = visibleElements.find(element => {
    const text = normalize(element.innerText || element.textContent || "");
    return text.length > 0 && text.length <= 120 && aliases.some(
      alias => text === alias || (alias.length > 3 && text.includes(alias))
    );
  });
}
if (!match) return null;
const target = clickable(match);
if (!visible(target)) return null;
const selected = (
  target.getAttribute("aria-selected") === "true" ||
  target.getAttribute("aria-current") === "true" ||
  target.getAttribute("aria-checked") === "true" ||
  target.matches(":checked") ||
  /(^|\s)(selected|current|active)(\s|$)/i.test(target.className || "")
);
target.scrollIntoView({block: "center"});
target.click();
return {
  tag: target.tagName,
  id: target.id || "",
  text: (target.innerText || target.textContent || "").replace(/\s+/g, " ").trim().slice(0, 160),
  selected,
};
"""


MARKETPLACE_SWITCHER_DIAGNOSTICS_SCRIPT = r"""
function deepElements(root) {
  const elements = [];
  for (const element of root.querySelectorAll("*")) {
    elements.push(element);
    if (element.shadowRoot) elements.push(...deepElements(element.shadowRoot));
  }
  return elements;
}
return deepElements(document)
  .filter(element => element.getClientRects().length > 0)
  .map(element => ({
    tag: element.tagName,
    id: element.id || "",
    role: element.getAttribute("role") || "",
    label: element.getAttribute("aria-label") || "",
    testid: element.getAttribute("data-testid") || "",
    text: (element.innerText || "").replace(/\s+/g, " ").trim().slice(0, 120),
  }))
  .filter(item => /switch|account|marketplace/i.test(`${item.id} ${item.role} ${item.label} ${item.testid}`))
  .slice(0, 30);
"""


MARKETPLACE_ALIASES = {
    "ES": ["Spain", "España", "Espagne", "Spanien", "Spagna", "Spanje", "Hiszpania", "İspanya", "ES"],
    "UK": [
        "United Kingdom", "Great Britain", "Royaume-Uni", "Vereinigtes Königreich",
        "Regno Unito", "Reino Unido", "Verenigd Koninkrijk", "Storbritannien",
        "Wielka Brytania", "Birleşik Krallık", "UK",
    ],
    "FR": ["France", "Frankreich", "Francia", "Frankrijk", "Frankrike", "Francja", "Fransa", "FR"],
    "BE": ["Belgium", "België", "Belgie", "Belgique", "Belgien", "Belgio", "Bélgica", "Belgia", "Belçika", "BE"],
    "NL": [
        "Netherlands", "Nederland", "Pays-Bas", "Niederlande", "Paesi Bassi",
        "Países Bajos", "Nederländerna", "Holandia", "Hollanda", "NL",
    ],
    "DE": ["Germany", "Deutschland", "Allemagne", "Germania", "Alemania", "Duitsland", "Tyskland", "Niemcy", "Almanya", "DE"],
    "IT": ["Italy", "Italia", "Italie", "Italien", "Italië", "Włochy", "İtalya", "IT"],
    "SE": ["Sweden", "Sverige", "Suède", "Schweden", "Svezia", "Suecia", "Zweden", "Szwecja", "İsveç", "SE"],
    "PL": ["Poland", "Polska", "Pologne", "Polen", "Polonia", "Polonya", "PL"],
    "TR": ["Turkey", "Türkiye", "Turkiye", "Turquie", "Türkei", "Turchia", "Turquía", "Turkije", "Turkiet", "Turcja", "TR"],
    "CA": ["Canada", "Kanada", "Canadá", "CA"],
    "US": [
        "United States", "United States of America", "États-Unis", "Vereinigte Staaten",
        "Stati Uniti", "Estados Unidos", "Verenigde Staten", "USA", "US",
    ],
    "MX": ["Mexico", "México", "Mexique", "Mexiko", "Messico", "Meksyk", "Meksika", "MX"],
}


def marketplace_url(marketplace: dict[str, str]) -> str:
    return f"https://{marketplace['domain']}{PAGE_PATH}"


def sanitize_url(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"}:
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def first_asin(value: str) -> str:
    match = ASIN_RE.search(value or "")
    return match.group(1).upper() if match else ""


def enrich_issue_row(row: dict) -> dict:
    text = row.get("text", "")
    asin_match = ASIN_RE.search(text)
    sku_match = SKU_RE.search(text)
    date_match = DATE_RE.search(text)
    enforcement_match = ENFORCEMENT_RE.search(text)
    impact_match = IMPACT_RE.search(text)
    status_match = STATUS_RE.search(text)

    policy = text[:date_match.start()].strip() if date_match else ""
    policy = VIEW_DETAILS_RE.sub("", policy)
    product_title = ""
    if date_match and asin_match and date_match.end() < asin_match.start():
        product_title = text[date_match.end():asin_match.start()].strip()

    return {
        **row,
        "asin": asin_match.group(1).upper() if asin_match else "",
        "sku": sku_match.group(1) if sku_match else "",
        "policy": policy,
        "reported_date": date_match.group(1) if date_match else "",
        "product_title": product_title,
        "enforcement": enforcement_match.group(1) if enforcement_match else "",
        "deadline": DEADLINE_RE.search(text).group(1) if DEADLINE_RE.search(text) else "",
        "impact": impact_match.group(1) if impact_match else "",
        "status": status_match.group(1).strip() if status_match else "",
    }


def filter_issue_rows(rows: list[dict]) -> list[dict]:
    candidates = []
    for row in rows:
        asin = first_asin(row.get("text", ""))
        if asin:
            candidates.append(enrich_issue_row({**row, "asin": asin}))
    issues = []
    for row in candidates:
        contains_smaller_issue = any(
            other is not row
            and other.get("code") == row.get("code")
            and other.get("page") == row.get("page")
            and row.get("text", "") != other.get("text", "")
            and other.get("text", "") in row.get("text", "")
            for other in candidates
        )
        if not contains_smaller_issue:
            issues.append(row)
    return issues


def default_profile_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "Importtoys" / "sellercentral-policy-profile"
    return Path.home() / ".importtoys" / "sellercentral-policy-profile"


def build_driver(profile_dir: Path, headless: bool) -> webdriver.Chrome:
    profile_dir.mkdir(parents=True, exist_ok=True)
    options = webdriver.ChromeOptions()
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--profile-directory=Default")
    options.add_argument("--disable-notifications")
    options.add_argument("--start-maximized")
    if headless:
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1600,1000")
    return webdriver.Chrome(options=options)


def wait_for_document(driver: webdriver.Chrome, timeout: int = 45) -> None:
    WebDriverWait(driver, timeout).until(
        lambda browser: browser.execute_script("return document.readyState") == "complete"
    )
    time.sleep(3)


def authentication_required(driver: webdriver.Chrome) -> bool:
    current_url = driver.current_url.lower()
    return any(marker in current_url for marker in LOGIN_MARKERS)


def marketplace_picker_required(driver: webdriver.Chrome) -> bool:
    current_url = driver.current_url.lower()
    if any(marker in current_url for marker in ("merchant-picker", "marketplace-picker", "select-marketplace")):
        return True
    text = driver.execute_script(
        "return (document.body && document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 12000).toLowerCase();"
    )
    return any(
        marker in text
        for marker in (
            "select a marketplace",
            "select marketplace",
            "choose a marketplace",
            "select a country",
            "choose a country",
        )
    )


def verify_policy_page(driver: webdriver.Chrome) -> None:
    if authentication_required(driver):
        raise RuntimeError("Seller Central authentication is not complete")
    if "/performance/account/health/product-policies" not in driver.current_url:
        raise RuntimeError(f"Seller Central did not open the Policy Compliance page: {driver.current_url}")


def seller_name_from_switcher(header_label: str, current_marketplace: str) -> str:
    header_label = " ".join((header_label or "").split())
    current_marketplace = " ".join((current_marketplace or "").split())
    if current_marketplace and header_label.casefold().endswith(current_marketplace.casefold()):
        return header_label[: -len(current_marketplace)].strip()
    return header_label


def normalize_marketplace_label(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    without_marks = "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )
    return re.sub(r"[^a-z0-9]+", " ", without_marks).strip()


def marketplace_name_matches(value: str, marketplace: dict[str, str]) -> bool:
    aliases = {
        normalize_marketplace_label(alias)
        for alias in MARKETPLACE_ALIASES.get(
            marketplace["code"],
            [marketplace["country"]],
        )
        if len(alias) > 3
    }
    return normalize_marketplace_label(value) in aliases


def marketplace_option_matches(
    text: str,
    descriptor: str,
    marketplace: dict[str, str],
) -> bool:
    if marketplace["id"].casefold() in (descriptor or "").casefold():
        return True
    return marketplace_name_matches(text, marketplace)


def current_marketplace_name(driver: webdriver.Chrome, timeout: int = 30) -> str:
    if not driver.find_elements(By.ID, "ngstrim-gaps-account-switcher"):
        return ""
    return WebDriverWait(driver, timeout).until(
        lambda browser: next(
            (
                element.text.strip()
                for element in browser.find_elements(
                    By.CSS_SELECTOR,
                    "#ngstrim-gaps-account-switcher "
                    ".dropdown-account-switcher-header-label-regional-child",
                )
                if element.is_displayed() and element.text.strip()
            ),
            None,
        )
    )


def verify_marketplace_selection(
    driver: webdriver.Chrome,
    marketplace: dict[str, str],
    timeout: int = 30,
) -> str:
    selected = current_marketplace_name(driver, timeout)
    if selected and not marketplace_name_matches(selected, marketplace):
        raise RuntimeError(
            f"Seller Central selected {selected!r} instead of "
            f"{marketplace['country']} ({marketplace['code']})"
        )
    return selected


def _switch_modern_marketplace(
    driver: webdriver.Chrome,
    marketplace: dict[str, str],
    timeout: int,
) -> bool:
    roots = driver.find_elements(By.ID, "ngstrim-gaps-account-switcher")
    if not roots:
        return False

    root = WebDriverWait(driver, timeout).until(
        lambda browser: next(
            (
                element
                for element in browser.find_elements(By.ID, "ngstrim-gaps-account-switcher")
                if element.is_displayed() and element.text.strip()
            ),
            None,
        )
    )
    header_labels = root.find_elements(By.CSS_SELECTOR, ".dropdown-account-switcher-header-label")
    region_labels = root.find_elements(
        By.CSS_SELECTOR,
        ".dropdown-account-switcher-header-label-regional-child",
    )
    header_label = header_labels[0].text.strip() if header_labels else root.text.strip()
    current_marketplace = region_labels[0].text.strip() if region_labels else ""
    if marketplace_name_matches(current_marketplace, marketplace):
        print(f"[{marketplace['code']}] Marketplace already selected: {current_marketplace}")
        return True

    account_name = seller_name_from_switcher(header_label, current_marketplace)
    previous_url = driver.current_url

    def visible_account_items(browser):
        return [
            element
            for element in browser.find_elements(
                By.CSS_SELECTOR,
                ".dropdown-account-switcher-list-item:not(.dropdown-account-switcher-list-item-indented)",
            )
            if element.is_displayed() and element.text.strip()
        ]

    toggle_candidates = root.find_elements(By.ID, "dropdown-account-switcher-container")
    toggle = next(
        (element for element in toggle_candidates if element.is_displayed()),
        root,
    )
    try:
        ActionChains(driver).move_to_element(toggle).click().perform()
    except WebDriverException:
        driver.execute_script("arguments[0].click();", toggle)
    account_items = WebDriverWait(driver, max(2, min(6, timeout))).until(
        visible_account_items
    )

    def find_account(browser):
        exact = next(
            (
                element
                for element in account_items
                if element.text.strip().casefold() == account_name.casefold()
            ),
            None,
        )
        if exact is not None:
            return exact
        if len(account_items) < 2:
            return None
        return next(
            (
                element
                for element in account_items
                if not re.fullmatch(r"[A-Z0-9]{10,}", element.text.strip(), re.IGNORECASE)
                and "see all accounts" not in element.text.casefold()
            ),
            None,
        )

    account = find_account(driver)
    if account is None:
        raise RuntimeError(f"Could not identify the seller account under {header_label!r}")

    ActionChains(driver).move_to_element(account).click().perform()
    country = WebDriverWait(driver, timeout).until(
        lambda browser: next(
            (
                element
                for element in browser.find_elements(
                    By.CSS_SELECTOR,
                    ".dropdown-account-switcher-list-item-indented",
                )
                if (
                    element.is_displayed()
                    and marketplace_option_matches(
                        element.text.strip(),
                        element.get_attribute("outerHTML") or "",
                        marketplace,
                    )
                )
            ),
            None,
        )
    )
    print(
        f"[{marketplace['code']}] Selecting {country.text.strip()} "
        f"under seller account {account.text.strip()}"
    )
    ActionChains(driver).move_to_element(country).click().perform()
    WebDriverWait(driver, timeout).until(lambda browser: browser.current_url != previous_url)
    WebDriverWait(driver, timeout).until(
        lambda browser: browser.execute_script("return document.readyState") == "complete"
    )
    time.sleep(2)
    return True


def switch_marketplace(
    driver: webdriver.Chrome,
    marketplace: dict[str, str],
    timeout: int = 30,
) -> None:
    if authentication_required(driver):
        raise RuntimeError("Seller Central authentication is not complete")

    try:
        if _switch_modern_marketplace(driver, marketplace, timeout):
            return
        previous_url = driver.current_url
        opener = WebDriverWait(driver, timeout).until(
            lambda browser: browser.execute_script(CLICK_MARKETPLACE_SWITCHER_SCRIPT)
        )
        print(f"[{marketplace['code']}] Opened marketplace switcher: {opener}")
        option = WebDriverWait(driver, timeout).until(
            lambda browser: browser.execute_script(
                CLICK_MARKETPLACE_OPTION_SCRIPT,
                marketplace["id"],
                MARKETPLACE_ALIASES.get(marketplace["code"], [marketplace["country"], marketplace["code"]]),
            )
        )
        print(f"[{marketplace['code']}] Selected marketplace automatically: {option}")
        if not option.get("selected"):
            WebDriverWait(driver, timeout).until(
                lambda browser: browser.current_url != previous_url
            )
        WebDriverWait(driver, timeout).until(
            lambda browser: browser.execute_script("return document.readyState") == "complete"
        )
        time.sleep(2)
    except TimeoutException as exc:
        diagnostics = driver.execute_script(MARKETPLACE_SWITCHER_DIAGNOSTICS_SCRIPT)
        raise RuntimeError(
            f"Could not automatically select {marketplace['country']} ({marketplace['code']}). "
            f"Visible switcher controls: {diagnostics}"
        ) from exc


def wait_for_greenlight(driver: webdriver.Chrome, signal_path: Path) -> None:
    signal_path.parent.mkdir(parents=True, exist_ok=True)
    signal_path.unlink(missing_ok=True)
    print(f"Waiting for greenlight signal: {signal_path}")
    while not signal_path.exists():
        if not driver.window_handles:
            raise RuntimeError("The Seller Central Chrome window was closed")
        time.sleep(1)
    signal_path.unlink(missing_ok=True)
    print("Greenlight received. Starting scrape.")


def wait_for_visual_confirmation(
    driver: webdriver.Chrome,
    signal_path: Path,
    prompt: str = "Confirm the policy accordions are visibly open.",
) -> None:
    signal_path.parent.mkdir(parents=True, exist_ok=True)
    signal_path.unlink(missing_ok=True)
    print(f"Visual checkpoint: {prompt}")
    print(f"Waiting for visual confirmation signal: {signal_path}")
    while not signal_path.exists():
        if not driver.window_handles:
            raise RuntimeError("The Seller Central Chrome window was closed")
        time.sleep(1)
    signal_path.unlink(missing_ok=True)
    print("Visual confirmation received. Starting pagination.")


def row_signature(rows: list[dict]) -> str:
    issue_rows = [row.get("text", "") for row in rows if first_asin(row.get("text", ""))]
    return "\n".join(issue_rows[:5])


def wait_for_policy_table(driver: webdriver.Chrome) -> None:
    def table_is_ready(browser: webdriver.Chrome) -> bool:
        browser.execute_script(EXPAND_VISIBLE_DETAILS_SCRIPT)
        rows = browser.execute_script(EXTRACT_ROWS_SCRIPT) or []
        return any(first_asin(row.get("text", "")) for row in rows)

    try:
        WebDriverWait(driver, 45).until(table_is_ready)
    except TimeoutException as exc:
        raise RuntimeError("Policy Compliance table did not finish loading") from exc


def collect_virtualized_page_rows(
    driver: webdriver.Chrome,
    max_steps: int = 100,
    internal_confirmation_path: Path | None = None,
) -> list[dict]:
    driver.execute_script(RESET_PRIMARY_SCROLL_SCRIPT)
    time.sleep(1)
    collected = {}

    def store_rows(rows: list[dict]) -> int:
        added = 0
        for row in rows:
            key = (
                row.get("text", ""),
                json.dumps(row.get("links", []), sort_keys=True),
            )
            if key not in collected:
                added += 1
            collected[key] = row
        return added

    processed_internal_paginators = set()
    pending_internal_confirmation = internal_confirmation_path

    def collect_visible_internal_pages() -> None:
        nonlocal pending_internal_confirmation
        groups = driver.execute_script(INTERNAL_PAGINATORS_SCRIPT) or []
        groups = [
            group
            for group in groups
            if group.get("id") not in processed_internal_paginators
            and int(group.get("total") or 0) > 1
        ]
        if not groups:
            return

        details = ", ".join(
            f"page={group.get('current')}/{group.get('total')} "
            f"items={group.get('totalItems')} rendered={group.get('rendered')}"
            for group in groups
        )
        print(f"  Visible nested KAT paginators: {details}")
        if pending_internal_confirmation is not None:
            wait_for_visual_confirmation(
                driver,
                pending_internal_confirmation,
                "Confirm the visible internal paginator is still on page 1 before page 2 is clicked.",
            )
            pending_internal_confirmation = None

        for group in groups:
            group_id = group.get("id")
            row_group_id = group.get("groupId")
            current_page = int(group.get("current") or 1)
            total_pages = int(group.get("total") or current_page)
            driver.execute_script(SCROLL_INTERNAL_GROUP_SCRIPT, row_group_id)
            time.sleep(0.5)
            print(f"  Internal accordion: {total_pages} pages")
            for target_page in range(current_page + 1, total_pages + 1):
                if not driver.execute_script(CLICK_INTERNAL_PAGE_SCRIPT, group_id, target_page):
                    raise RuntimeError(
                        f"Could not activate internal accordion page {target_page}/{total_pages}"
                    )
                try:
                    WebDriverWait(driver, 30).until(
                        lambda browser: browser.execute_script(
                            INTERNAL_PAGINATION_STATE_SCRIPT,
                            group_id,
                        ) == target_page
                    )
                except TimeoutException as exc:
                    raise RuntimeError(
                        f"Internal accordion page {target_page}/{total_pages} did not load"
                    ) from exc
                time.sleep(1)
                driver.execute_script(SCROLL_INTERNAL_GROUP_SCRIPT, row_group_id)
                time.sleep(0.5)
                expanded = int(driver.execute_script(EXPAND_VISIBLE_DETAILS_SCRIPT) or 0)
                if expanded:
                    time.sleep(0.5)
                added = store_rows(driver.execute_script(EXTRACT_ROWS_SCRIPT) or [])
                print(f"  Internal page {target_page}/{total_pages}: {added} new rows")
            processed_internal_paginators.add(group_id)

    stable_at_end = 0
    for _ in range(max_steps):
        expanded = int(driver.execute_script(EXPAND_VISIBLE_DETAILS_SCRIPT) or 0)
        if expanded:
            time.sleep(0.5)
        store_rows(driver.execute_script(EXTRACT_ROWS_SCRIPT) or [])
        collect_visible_internal_pages()

        moved = int(driver.execute_script(SCROLL_PRIMARY_SCRIPT) or 0)
        if moved:
            stable_at_end = 0
        else:
            stable_at_end += 1
            if stable_at_end >= 2:
                break
        time.sleep(0.6)

    return list(collected.values())


def normalize_rows(raw_rows: list[dict], marketplace: dict[str, str], page_number: int) -> list[dict]:
    normalized = []
    for row in raw_rows:
        text = (row.get("text") or "").strip()
        cells = [str(cell).strip() for cell in row.get("cells", []) if str(cell).strip()]
        links = [
            {"text": str(link.get("text") or "").strip(), "url": sanitize_url(str(link.get("url") or ""))}
            for link in row.get("links", [])
            if sanitize_url(str(link.get("url") or ""))
        ]
        normalized.append({
            "marketplace_id": marketplace["id"],
            "country": marketplace["country"],
            "code": marketplace["code"],
            "page": page_number,
            "asin": first_asin(text),
            "text": text,
            "cells": cells,
            "links": links,
            "messages": [str(message).strip() for message in row.get("messages", []) if str(message).strip()],
        })
    return normalized


def scrape_marketplace(
    driver: webdriver.Chrome,
    marketplace: dict[str, str],
    max_pages: int,
    navigate: bool = True,
    visual_confirmation_path: Path | None = None,
    require_outer_pagination: bool = False,
) -> list[dict]:
    if navigate:
        url = marketplace_url(marketplace)
        print(f"[{marketplace['code']}] Opening {url}")
        driver.get(url)
    else:
        print(f"[{marketplace['code']}] Scraping manually selected marketplace at {sanitize_url(driver.current_url)}")
    wait_for_document(driver)
    verify_policy_page(driver)
    wait_for_policy_table(driver)
    time.sleep(2)
    if visual_confirmation_path is not None:
        wait_for_visual_confirmation(driver, visual_confirmation_path)

    collected = []
    visited_pages = set()
    for _ in range(max_pages):
        pagination_page = driver.execute_script(PAGINATION_STATE_SCRIPT)
        has_pagination = isinstance(pagination_page, int)
        page_number = pagination_page if has_pagination else 1
        if page_number in visited_pages:
            print(f"[{marketplace['code']}] Stopping before revisiting page {page_number}")
            break
        visited_pages.add(page_number)

        internal_confirmation_path = None
        if visual_confirmation_path is not None and page_number == 1:
            internal_confirmation_path = visual_confirmation_path.with_name(
                "confirm_internal_pagination.signal"
            )
        raw_rows = collect_virtualized_page_rows(
            driver,
            internal_confirmation_path=internal_confirmation_path,
        )
        page_after_collection = driver.execute_script(PAGINATION_STATE_SCRIPT)
        if require_outer_pagination and not isinstance(page_after_collection, int):
            diagnostics = driver.execute_script(PAGINATION_DIAGNOSTICS_SCRIPT) or []
            print(f"[{marketplace['code']}] Live KAT pagination diagnostics: {diagnostics}")
            raise RuntimeError("Expected outer Policy Compliance paginator was not found")
        if not has_pagination and isinstance(page_after_collection, int):
            has_pagination = True
            page_number = page_after_collection
        if has_pagination and page_after_collection != page_number:
            raise RuntimeError(
                f"Amazon page changed during collection ({page_number} to {page_after_collection})"
            )
        page_rows = filter_issue_rows(normalize_rows(raw_rows, marketplace, page_number))
        if not page_rows:
            raw_asins = sum(1 for row in raw_rows if first_asin(row.get("text", "")))
            print(
                f"[{marketplace['code']}] Page {page_number} diagnostics: "
                f"raw_rows={len(raw_rows)} raw_asin_rows={raw_asins}"
            )
        collected.extend(page_rows)
        print(f"[{marketplace['code']}] Page {page_number}: {len(page_rows)} policy rows")
        current_signature = row_signature(page_rows)
        if not has_pagination:
            break

        expected_page = page_number + 1
        advanced = False
        for attempt in range(1, 4):
            click_result = driver.execute_script(CLICK_NEXT_SCRIPT)
            if click_result == "end":
                break
            if click_result != "clicked":
                if require_outer_pagination:
                    diagnostics = driver.execute_script(PAGINATION_DIAGNOSTICS_SCRIPT) or []
                    print(f"[{marketplace['code']}] Outer click diagnostics: {diagnostics}")
                    raise RuntimeError(
                        f"Could not activate outer Policy Compliance page {expected_page}"
                    )
                break
            try:
                WebDriverWait(driver, 30).until(
                    lambda browser: (
                        browser.execute_script(PAGINATION_STATE_SCRIPT) == expected_page
                        and row_signature(
                            filter_issue_rows(
                                normalize_rows(
                                    browser.execute_script(EXTRACT_ROWS_SCRIPT),
                                    marketplace,
                                    expected_page,
                                )
                            )
                        ) != current_signature
                    )
                )
            except TimeoutException:
                print(
                    f"[{marketplace['code']}] Page {expected_page} did not activate "
                    f"(attempt {attempt}/3)"
                )
                continue
            time.sleep(2)
            if driver.execute_script(PAGINATION_STATE_SCRIPT) == expected_page:
                advanced = True
                break
            print(
                f"[{marketplace['code']}] Page {expected_page} did not remain active "
                f"(attempt {attempt}/3)"
            )
        if not advanced:
            break
    return collected


def write_exports(
    output_dir: Path,
    rows: list[dict],
    errors: list[dict],
    marketplace_codes: list[str] | None = None,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    codes = marketplace_codes or [item.get("code", "") for item in [*rows, *errors]]
    code_label = "-".join(sorted({code.upper() for code in codes if code})) or "UNKNOWN"
    payload = {
        "scraped_at": now.isoformat(),
        "marketplaces": code_label.split("-"),
        "row_count": len(rows),
        "errors": errors,
        "rows": rows,
    }

    json_path = output_dir / f"policy_compliance_{code_label}_{stamp}.json"
    csv_path = output_dir / f"policy_compliance_{code_label}_{stamp}.csv"
    latest_json_path = output_dir / f"policy_compliance_{code_label}_latest.json"
    latest_csv_path = output_dir / f"policy_compliance_{code_label}_latest.csv"

    json_text = json.dumps(payload, ensure_ascii=False, indent=2)
    json_path.write_text(json_text, encoding="utf-8")
    if rows:
        latest_json_path.write_text(json_text, encoding="utf-8")

    fieldnames = (
        "marketplace_id",
        "country",
        "code",
        "page",
        "asin",
        "sku",
        "policy",
        "reported_date",
        "product_title",
        "enforcement",
        "deadline",
        "impact",
        "status",
        "messages",
        "text",
        "cells",
        "links",
    )
    csv_paths = (csv_path, latest_csv_path) if rows else (csv_path,)
    for path in csv_paths:
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow({
                    **{field: row.get(field, "") for field in fieldnames},
                    "cells": json.dumps(row.get("cells", []), ensure_ascii=False),
                    "links": json.dumps(row.get("links", []), ensure_ascii=False),
                    "messages": json.dumps(row.get("messages", []), ensure_ascii=False),
                })
    return json_path, csv_path


def parse_marketplaces(value: str) -> list[dict[str, str]]:
    requested = {part.strip().upper() for part in value.split(",") if part.strip()}
    if not requested or "ALL" in requested:
        return list(MARKETPLACES)
    selected = [marketplace for marketplace in MARKETPLACES if marketplace["code"] in requested]
    missing = requested - {marketplace["code"] for marketplace in selected}
    if missing:
        raise ValueError(f"Unknown marketplace codes: {', '.join(sorted(missing))}")
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--marketplaces", default="ALL", help="Comma-separated codes, for example DE,FR,NL")
    parser.add_argument("--max-pages", type=int, default=50)
    parser.add_argument("--headless", action="store_true", help="Requires an already authenticated profile")
    parser.add_argument(
        "--wait-for-greenlight",
        action="store_true",
        help="Open Chrome and wait for an external signal before scraping",
    )
    parser.add_argument(
        "--manual-marketplace",
        action="store_true",
        help="Keep the current Seller Central URL and scrape the marketplace selected manually",
    )
    parser.add_argument(
        "--wait-for-accordion-feedback",
        action="store_true",
        help="Pause after opening policy accordions so their visible state can be confirmed",
    )
    parser.add_argument(
        "--keep-open-on-error",
        action="store_true",
        help="Keep Chrome open after an error until an external close signal is received",
    )
    parser.add_argument(
        "--require-outer-pagination",
        action="store_true",
        help="Treat a missing outer Policy Compliance paginator as an error",
    )
    parser.add_argument("--profile-dir", type=Path, default=default_profile_dir())
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "instance" / "policy_compliance",
    )
    args = parser.parse_args()
    greenlight_file = args.output_dir / "start_scrape.signal"
    visual_confirmation_file = args.output_dir / "confirm_accordions.signal"
    close_after_error_file = args.output_dir / "close_after_error.signal"

    try:
        marketplaces = parse_marketplaces(args.marketplaces)
    except ValueError as exc:
        parser.error(str(exc))

    driver = None
    rows = []
    errors = []
    entry_url = None
    try:
        driver = build_driver(args.profile_dir.resolve(), args.headless)
        if args.wait_for_greenlight:
            entry_code = "US" if marketplaces[0]["code"] in NA_MARKETPLACE_CODES else "DE"
            entry_marketplace = next(item for item in MARKETPLACES if item["code"] == entry_code)
            entry_url = marketplace_url(entry_marketplace)
            driver.get(entry_url)
            wait_for_greenlight(driver, greenlight_file.resolve())
            if args.manual_marketplace:
                print(f"Reopening fixed compliance URL after marketplace selection: {entry_url}")
                driver.get(entry_url)
        for marketplace in marketplaces:
            try:
                rows.extend(
                    scrape_marketplace(
                        driver,
                        marketplace,
                        args.max_pages,
                        navigate=not args.manual_marketplace,
                        visual_confirmation_path=(
                            visual_confirmation_file.resolve()
                            if args.wait_for_accordion_feedback
                            else None
                        ),
                        require_outer_pagination=args.require_outer_pagination,
                    )
                )
            except (RuntimeError, TimeoutException, WebDriverException) as exc:
                print(f"[{marketplace['code']}] Failed: {exc}", file=sys.stderr)
                errors.append({"code": marketplace["code"], "error": str(exc)})
        if errors and args.keep_open_on_error:
            wait_for_visual_confirmation(
                driver,
                close_after_error_file.resolve(),
                "A scraper error occurred. Inspect the browser, then confirm it may close.",
            )
    finally:
        if driver is not None:
            driver.quit()

    marketplace_codes = [marketplace["code"] for marketplace in marketplaces]
    json_path, csv_path = write_exports(args.output_dir.resolve(), rows, errors, marketplace_codes)
    print(f"Saved {len(rows)} rows to {json_path}")
    print(f"Saved CSV to {csv_path}")
    return 1 if errors and not rows else 0


if __name__ == "__main__":
    raise SystemExit(main())
