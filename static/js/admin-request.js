(() => {
    const send = window.fetch.bind(window);
    window.fetch = (input, options) => {
        const method = (options?.method || input?.method || 'GET').toUpperCase();
        const url = new URL(input?.url || input, document.baseURI);
        if (url.origin !== location.origin || /^(GET|HEAD|OPTIONS)$/.test(method)) {
            return send(input, options);
        }
        const headers = new Headers(options?.headers ?? input?.headers);
        headers.set('X-Admin-CSRF', document.querySelector('meta[name="admin-csrf"]').content);
        return send(input, { ...options, headers, redirect: 'error' });
    };
})();
