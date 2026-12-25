(function (root) {
    'use strict';

    function toDataURL(text, size = 240) {
        const factory = root.qrcode;
        if (typeof text !== 'string' || !text || text.length > 2048 ||
                !Number.isInteger(size) || size < 100 || size > 512) {
            throw new Error('Invalid local QR input');
        }
        if (typeof factory !== 'function' || typeof factory.stringToBytesFuncs?.['UTF-8'] !== 'function') {
            throw new Error('Local QR library unavailable');
        }
        const utf8 = factory.stringToBytesFuncs['UTF-8'];
        if (utf8(text).length > 2048) throw new Error('Local QR input too long');
        const previous = factory.stringToBytes;
        try {
            // Byte data is captured synchronously; leave other QR consumers unchanged.
            factory.stringToBytes = utf8;
            const code = factory(0, 'M');
            code.addData(text, 'Byte');
            code.make();
            const cell = Math.max(1, Math.floor(size / (code.getModuleCount() + 8)));
            return code.createDataURL(cell, cell * 4);
        } finally {
            factory.stringToBytes = previous;
        }
    }

    root.PanLocalQr = Object.freeze({toDataURL});
})(window);
