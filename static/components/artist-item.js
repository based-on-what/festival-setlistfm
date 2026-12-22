import { escapeHtml } from './utils.js';

/**
 * createArtistItem - factory for a draggable lineup (bill) row.
 *
 * Returns a <li> element. Drag event handlers are attached by the caller
 * (app.js) via attachDragHandlers(), since they need access to store state.
 *
 * Data-action attributes drive delegated click handling in app.js:
 *   data-action="remove" data-id="..."   -> remove artist
 *   data-action="swap"   data-index="N"  -> mobile swap-reorder
 *
 * @param {object} artist          - { id, name, festival?: { label } }
 * @param {number} index           - position in list (for data-index)
 * @param {object} [opts]
 * @param {boolean} [opts.isSwapSelected=false]
 * @returns {HTMLLIElement}
 */
export function createArtistItem(artist, index, { isSwapSelected = false } = {}) {
  const li = document.createElement('li');
  li.className = 'artist-item';
  li.draggable = true;

  const handleClass = `drag-handle${isSwapSelected ? ' swap-selected' : ''}`;
  const billNumber = String(index + 1).padStart(2, '0');

  li.innerHTML = `
    <span class="artist-item-index" aria-hidden="true">${billNumber}</span>
    <span class="artist-item-body">
      <span class="artist-item-name"></span>
    </span>
    <span class="${handleClass}"
          data-action="swap" data-index="${index}"
          role="button" tabindex="0"
          aria-label="Drag to reorder, or tap to swap position">&#x283F;</span>
    <button class="remove-btn"
            data-action="remove"
            data-id="${escapeHtml(String(artist.id))}">&#x2715;</button>
  `;

  // Safe text - not in innerHTML
  li.querySelector('.artist-item-name').textContent = artist.name;
  li.querySelector('.remove-btn').setAttribute('aria-label', `Remove ${artist.name} from lineup`);

  // setlist.fm API terms: show the attribution link each API response carries.
  if (typeof artist.url === 'string' && artist.url.startsWith('https://www.setlist.fm/')) {
    const source = document.createElement('a');
    source.className = 'artist-item-source';
    source.href = artist.url;
    source.target = '_blank';
    source.rel = 'noopener noreferrer';
    source.textContent = 'setlist.fm';
    source.draggable = false;
    li.querySelector('.artist-item-body').appendChild(source);
  }

  if (artist.festival?.label) {
    const origin = document.createElement('span');
    origin.className = 'artist-item-origin';
    origin.textContent = artist.festival.label;
    origin.title = `Imported from ${artist.festival.label}`;
    li.querySelector('.artist-item-body').appendChild(origin);
  }

  return li;
}
