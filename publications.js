(() => {
    const MY_NAMES = ["Heng Zhao", "Zhao, Heng"];
    const container = document.getElementById('pub-container');

    function escapeHtml(value) {
        return String(value || '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[char]));
    }

    function parseBibtex(bibtexData) {
        const entries = [];
        const regex = /@(\w+)\s*\{\s*([^,]*),\s*([\s\S]*?)\s*\}(?=\s*@|\s*$)/g;
        let match;
        while ((match = regex.exec(bibtexData)) !== null) {
            const entry = { type: match[1], key: match[2].trim() };
            const content = match[3];
            content.replace(/(\w+)\s*=\s*(?:\{([\s\S]*?)\}|"([\s\S]*?)"|(\w+)),?/g,
                (m, key, value1, value2, value3) => {
                    entry[key.toLowerCase()] = (value1 || value2 || value3 || '').replace(/\s+/g, ' ').trim();
                });
            entries.push(entry);
        }
        return entries;
    }

    function renderAuthors(authorField) {
        return (authorField || '').split(' and ').map(author => {
            const safeAuthor = escapeHtml(author);
            return MY_NAMES.some(name => author.includes(name))
                ? `<strong><u>${safeAuthor}</u></strong>`
                : safeAuthor;
        }).join(', ');
    }

    function renderPubs(bibtexData) {
        const entries = parseBibtex(bibtexData);
        if (entries.length === 0) {
            container.innerHTML = '<div style="color:var(--text-secondary); font-style:italic;">No publications found.</div>';
            return;
        }

        container.innerHTML = entries.map(entry => {
            const note = entry.note || '';
            const isAward = /award|best/i.test(note);
            const isPreprint = /preprint/i.test(note) || (!entry.journal && !entry.booktitle && !entry.venue && entry.eprint);
            const figure = entry.image || '';
            const paperUrl = entry.url || (entry.eprint ? `https://arxiv.org/abs/${entry.eprint}` : '#');
            const venue = entry.venue || entry.booktitle || entry.journal || '';
            const thumbnail = figure.replace(/\.pdf$/i, '.png');
            const thumb = figure
                ? `<div class="pub-thumb-link is-loading" data-figure="${escapeHtml(figure)}" role="link" tabindex="0" aria-label="Open framework figure for ${escapeHtml(entry.title)}"><span class="pub-thumb-placeholder">PDF</span><img class="pub-thumb" data-src="${escapeHtml(thumbnail)}" loading="lazy" decoding="async" alt="Framework figure preview"></div>`
                : '<div class="pub-thumb-link is-empty" aria-hidden="true"></div>';
            const venueTag = venue
                ? `<span class="tag">${escapeHtml(venue)}</span>`
                : (!isPreprint && note && !/published/i.test(note) ? `<span class="tag">${escapeHtml(note)}</span>` : '');
            const statusTag = isPreprint ? '<span class="pub-status">Preprint</span>' : '';

            return `
                <div class="timeline-item">
                    <div class="timeline-marker">
                        <div class="timeline-dot ${isAward ? 'award' : ''}"></div>
                        <div class="timeline-year">${escapeHtml(entry.year || '----')}</div>
                        <div class="timeline-line"></div>
                    </div>
                    <a href="${escapeHtml(paperUrl)}" target="_blank" rel="noopener" class="pub-card ${isAward ? 'award' : ''}">
                        <div class="pub-card-inner">
                            ${thumb}
                            <div>
                                <div class="pub-title-row"><div class="pub-title">${escapeHtml(entry.title)}</div>${statusTag}</div>
                                <div class="pub-info">${renderAuthors(entry.author)}</div>
                                <div class="tag-row">${venueTag}${isAward ? `<span class="tag highlight">${escapeHtml(note)}</span>` : ''}</div>
                            </div>
                        </div>
                    </a>
                </div>`;
        }).join('');

        container.querySelectorAll('.pub-thumb-link[data-figure]').forEach(thumb => {
            const openFigure = () => window.open(thumb.dataset.figure, '_blank', 'noopener');
            thumb.addEventListener('click', event => {
                event.preventDefault();
                event.stopPropagation();
                openFigure();
            });
            thumb.addEventListener('keydown', event => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    event.stopPropagation();
                    openFigure();
                }
            });
        });

        const lazyThumbnails = container.querySelectorAll('img[data-src]');
        const loadThumbnail = thumbnailImage => {
            if (thumbnailImage.dataset.loaded) return;
            thumbnailImage.dataset.loaded = 'true';
            thumbnailImage.addEventListener('load', () => thumbnailImage.parentElement.classList.remove('is-loading'), { once: true });
            thumbnailImage.addEventListener('error', () => {
                thumbnailImage.hidden = true;
                thumbnailImage.parentElement.classList.remove('is-loading');
            }, { once: true });
            thumbnailImage.src = thumbnailImage.dataset.src;
        };
        if ('IntersectionObserver' in window) {
            const observer = new IntersectionObserver((observations, currentObserver) => {
                observations.forEach(observation => {
                    if (!observation.isIntersecting) return;
                    loadThumbnail(observation.target);
                    currentObserver.unobserve(observation.target);
                });
            }, { rootMargin: '80px 0px' });
            lazyThumbnails.forEach(thumbnailImage => observer.observe(thumbnailImage));
        } else {
            lazyThumbnails.forEach(loadThumbnail);
        }
    }

    fetch('./pubs.bib')
        .then(response => {
            if (!response.ok) throw new Error(`Failed to load pubs.bib: ${response.status}`);
            return response.text();
        })
        .then(renderPubs)
        .catch(error => {
            console.error(error);
            container.innerHTML = `<div style="color:#c0392b;">Failed to load publications: ${escapeHtml(error.message)}</div>`;
        });
})();
