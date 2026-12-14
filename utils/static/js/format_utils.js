"use strict";

// Shared formatting helpers for feature detail and summary rendering.
// Loaded site-wide by the base templates ahead of dependent scripts, so map
// modules can call these without relying on implicit script order.

function formatHeader(key) {
    return key
        .replace(/([A-Z])/g, ' $1')
        .replace(/_/g, ' ')
        .replace(/\w\S*/g, txt => txt.charAt(0).toUpperCase() + txt.substr(1).toLowerCase())
        .trim();
}

function formatList(value, separator) {
    if (!value) {
        return '';
    }
    const items = value.split(separator).filter(item => item.trim());
    if (items.length === 0) {
        return '';
    }

    const list = document.createElement('ul');
    list.className = 'list-disc pl-4';
    items.forEach(item => {
        const li = document.createElement('li');
        li.textContent = item.trim();
        list.appendChild(li);
    });
    return list;
}

function truncateUrl(url, maxLength = 40) {
    return url.length > maxLength ? url.substring(0, maxLength) + '...' : url;
}

function isHttpUrl(url) {
    try {
        const { protocol } = new URL(url);
        return protocol === 'http:' || protocol === 'https:';
    } catch (_) {
        return false;
    }
}

function formatUrls(urlString) {
    if (!urlString) {
        return '';
    }
    const urls = urlString.split(', ').filter(Boolean);
    if (urls.length === 0) {
        return '';
    }

    const list = document.createElement('ul');
    list.className = 'list-disc pl-4';
    urls.forEach(url => {
        const li = document.createElement('li');
        if (isHttpUrl(url)) {
            const a = document.createElement('a');
            a.href = url;
            a.title = url;
            a.target = '_blank';
            a.rel = 'noopener noreferrer';
            a.className = 'url-link hover:text-blue-600';
            a.textContent = truncateUrl(url);
            li.appendChild(a);
        } else {
            li.textContent = url;
        }
        list.appendChild(li);
    });
    return list;
}

// Formatters return either plain values (rendered as text) or DOM nodes.
function appendFormattedValue(parent, value) {
    if (value && typeof value === 'object' && typeof value.nodeType === 'number') {
        parent.appendChild(value);
    } else {
        parent.appendChild(document.createTextNode(String(value)));
    }
}

const DEFAULT_FIELD_FORMAT = (value) => value || '';

/**
 * Build a fieldConfig object for renderFeatureDetails-style renderers.
 * Accepts shorthand booleans (include flag with the default format) or
 * { include, format } entries; omitted keys default to include: true and the
 * default format.
 */
function createFieldConfig(fields) {
    const config = {};
    Object.entries(fields).forEach(([key, def]) => {
        config[key] = typeof def === 'boolean'
            ? { include: def, format: DEFAULT_FIELD_FORMAT }
            : { include: def.include !== false, format: def.format || DEFAULT_FIELD_FORMAT };
    });
    return config;
}
