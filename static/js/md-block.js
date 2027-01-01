// <md-block>: shows the Markdown text inside it, formatted.
// The text comes from alerts, so HTML in it is shown as text and the result is sanitized.
(function () {
    const escapeHtml = (text) => text.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
    const markdown = new marked.Marked({gfm: true, renderer: {html: (token) => escapeHtml(token.text)}});

    customElements.define('md-block', class extends HTMLElement {
        connectedCallback() {
            if (this.hasAttribute('rendered')) return;
            this.innerHTML = DOMPurify.sanitize(markdown.parse(this.textContent.trim()));
            this.setAttribute('rendered', '');
            if (window.Prism) Prism.highlightAllUnder(this);
        }
    });
})();
