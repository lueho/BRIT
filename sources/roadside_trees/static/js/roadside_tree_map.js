"use strict";

// Earlier coverage responses linked to the credits under this fragment.
if (window.location.hash === '#inventories') {
    window.location.replace('#datasets');
}

function initRoadsideTreeFilters(coverage, config) {
    const form = document.getElementById('tree-filters');
    const active = document.getElementById('tree-active-filters');
    const count = document.getElementById('tree-filter-count');
    const clear = document.getElementById('tree-clear');
    const reset = document.getElementById('coverage-reset');
    const groups = Array.from(form.querySelectorAll('[data-filter-label]'), group => ({
        element: group,
        label: group.dataset.filterLabel,
        fields: Array.from(group.querySelectorAll('[name]')),
        details: group.closest('details'),
    }));
    const fields = groups.flatMap(group => group.fields);
    const endpoint = new URL(config.coverageUrl, window.location.origin);
    const initial = new URLSearchParams(endpoint.search);
    // Only form parameters are editable. Keep the server's revision on every request.
    for (const field of fields) endpoint.searchParams.delete(field.name);

    function updateAvailableFilters(dataset) {
        const available = config.datasetFilters[dataset];
        for (const group of groups) {
            const name = group.fields[0].name.replace(/_min$/, '');
            if (name === 'dataset') continue;
            const hidden = Boolean(available && !available.includes(name));
            group.element.hidden = hidden;
            for (const field of group.fields) field.disabled = hidden;
        }
    }

    function describe([first, last]) {
        if (!last) return first.selectedOptions?.[0]?.textContent || first.value;
        if (!first.value) return `≤ ${last.value}`;
        if (!last.value) return `≥ ${first.value}`;
        return `${first.value}–${last.value}`;
    }

    function filterButton(group, applied) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-sm tree-filter-chip';
        button.textContent = `${group.label} · ${describe(group.fields)}`;
        button.setAttribute('aria-label', `Remove ${button.textContent}`);
        button.addEventListener('click', () => {
            // Remove from the applied selection, never submit other unfinished edits.
            const next = new URLSearchParams(applied);
            for (const field of group.fields) next.delete(field.name);
            apply(next, true);
            (active.children[0] || reset).focus({preventScroll: true});
        });
        return button;
    }

    function apply(params, push) {
        const query = new URLSearchParams();
        const url = new URL(endpoint);
        updateAvailableFilters(params.get('dataset'));
        for (const field of fields) {
            field.setCustomValidity('');
            field.value = field.disabled ? '' : params.get(field.name) || '';
            if (!field.value) continue;
            query.set(field.name, field.value);
            url.searchParams.set(field.name, field.value);
        }

        const applied = groups.filter(group => group.fields.some(field => field.value));
        for (const group of applied) {
            if (group.details) group.details.open = true;
        }
        active.replaceChildren(...applied.map(group => filterButton(group, query)));
        active.hidden = !applied.length;
        clear.disabled = !applied.length;
        count.textContent = applied.length ? `(${applied.length})` : '';
        if (push) {
            const page = new URL(window.location.href);
            page.search = query.toString();
            page.hash = '';
            if (page.href !== window.location.href) history.pushState(null, '', page);
        }
        reset.href = window.location.href;
        reset.textContent = applied.length ? 'Fit results' : 'Full extent';
        bootstrap.Offcanvas.getInstance(form)?.hide();
        coverage.hide();
        config.filtered = applied.length > 0;
        config.coverageUrl = url.href;
        coverage.show(false);
    }

    form.addEventListener('input', event => {
        if (event.target.name === 'dataset') updateAvailableFilters(event.target.value);
        clear.disabled = false;
        for (const field of fields) field.setCustomValidity('');
    });
    form.addEventListener('invalid', event => {
        const details = event.target.closest('details');
        if (details) details.open = true;
    }, true);
    form.addEventListener('submit', event => {
        event.preventDefault();
        for (const {fields: [low, high], details} of groups) {
            if (!low.disabled && low.value && high?.value && Number(low.value) > Number(high.value)) {
                if (details) details.open = true;
                high.setCustomValidity('Maximum must be at least the minimum.');
            }
        }
        if (!form.reportValidity()) return;
        const query = new URLSearchParams();
        for (const field of fields) {
            if (!field.disabled) query.set(field.name, field.value.trim());
        }
        apply(query, true);
    });
    clear.addEventListener('click', () => apply(new URLSearchParams(), true));
    const restore = () => apply(new URLSearchParams(window.location.search), false);
    window.addEventListener('popstate', restore);
    config.onDatasetsChanged = () => {
        window.removeEventListener('popstate', restore);
        document.getElementById('tree-filter-toggle').remove();
        active.remove();
        const drawer = bootstrap.Offcanvas.getInstance(form);
        if (drawer && form.classList.contains('show')) {
            form.addEventListener('hidden.bs.offcanvas', () => form.remove(), {once: true});
            drawer.hide();
        } else {
            form.remove();
        }
    };
    apply(initial, false);
}
