/* Resource import formats, kept independent of the page for regression checks. */
const ResourceImport = (() => {
    function isValidLink(value) {
        const link = String(value || '').trim();
        if (!link || /[\s<>\x00-\x1f\x7f]/.test(link)) return false;
        if (/^https?:\/\/[^/?#\\]/i.test(link)) {
            if (link.includes('\\')) return false;
            try {
                const url = new URL(link);
                return Boolean(url.hostname && url.port !== '0' && !url.username && !url.password);
            } catch (_) { return false; }
        }
        return /^magnet:\?(?:[^#]*&)?xt=urn:bt(?:ih|mh):[a-z0-9]+(?:&[^#]*)?$/i.test(link)
            || /^thunder:\/\/[a-z0-9+/=]+\/?$/i.test(link)
            || /^ed2k:\/\/\|file\|[^|]+\|\d+\|[a-f0-9]{32}\|\/?$/i.test(link);
    }

    function readDelimited(content, delimiter) {
        const rows = [];
        let row = [], field = '', quoted = false;
        for (let i = 0; i < content.length; i++) {
            const char = content[i];
            if (char === '"') {
                if (quoted && content[i + 1] === '"') { field += '"'; i++; }
                else if (quoted || !field.trim()) quoted = !quoted;
                else field += char;
            } else if (char === delimiter && !quoted) {
                row.push(field.trim()); field = '';
            } else if ((char === '\n' || char === '\r') && !quoted) {
                row.push(field.trim());
                if (row.some(Boolean)) rows.push(row);
                row = []; field = '';
                if (char === '\r' && content[i + 1] === '\n') i++;
            } else field += char;
        }
        if (quoted) throw new Error('CSV 引号未闭合，请检查后重试');
        row.push(field.trim());
        if (row.some(Boolean)) rows.push(row);
        return rows;
    }

    function parse(content, matchCloud = () => '其他') {
        content = String(content || '').replace(/^\uFEFF/, '').trim();
        if (!content) return [];
        const complete = (record, index) => ({
            ...record,
            name: record.name || `未命名资源 ${index + 1}`,
            cloud_name: record.cloud_name || matchCloud(record.share_link || ''),
        });
        const fields = { '标题': 'name', name: 'name', '链接': 'share_link', '分享链接': 'share_link', share_link: 'share_link',
            '云盘': 'cloud_name', '网盘': 'cloud_name', '云盘名称': 'cloud_name', '网盘名称': 'cloud_name', cloud: 'cloud_name', cloud_name: 'cloud_name',
            '类型': 'type', type: 'type', '备注': 'remarks', remark: 'remarks', remarks: 'remarks' };
        const fieldPattern = /^(标题|name|链接|分享链接|share_link|云盘|网盘|云盘名称|网盘名称|cloud|cloud_name|类型|type|备注|remark|remarks)[:：]\s*(.*)$/i;
        const lines = content.split(/\r?\n/);
        if (fieldPattern.test(lines[0].trim())) {
            const records = [];
            let record = {}, lastField = '';
            const flush = () => {
                if (record.name || record.share_link) records.push(complete(record, records.length));
                record = {}; lastField = '';
            };
            for (const line of lines) {
                const match = line.trim().match(fieldPattern);
                if (match) {
                    const key = fields[match[1].toLowerCase()];
                    if ((key === 'name' && record.name) || (key === 'share_link' && record.share_link)) flush();
                    record[key] = match[2].trim(); lastField = key;
                } else if (lastField === 'remarks' && line.trim()) record.remarks += '\n' + line;
            }
            flush();
            return records;
        }

        const firstLine = lines[0];
        const firstUrl = firstLine.search(/https?:\/\/|magnet:\?|ed2k:\/\/|thunder:\/\//i);
        const prefix = firstUrl < 0 ? firstLine : firstLine.slice(0, firstUrl);
        const delimiter = prefix.includes('\t') ? '\t' : prefix.includes(',') ? ',' : null;
        if (delimiter) {
            const rows = readDelimited(content, delimiter);
            const header = rows[0].map(value => fields[value.toLowerCase()] || value.toLowerCase());
            const hasHeader = header.includes('name') && header.includes('share_link');
            return rows.slice(hasHeader ? 1 : 0).map((values, index) => {
                const record = {};
                if (hasHeader) header.forEach((key, column) => { if (Object.values(fields).includes(key)) record[key] = values[column] || ''; });
                else {
                    record.name = values[0]; record.share_link = values[1] || '';
                    record.type = values[2] || ''; record.remarks = values.slice(3).join(' ');
                }
                return complete(record, index);
            });
        }

        return lines.flatMap((line, index) => {
            const match = line.match(/(?:https?:\/\/|magnet:\?|ed2k:\/\/|thunder:\/\/)[^\s<>，]+/i);
            if (!match) return [];
            let link = match[0].replace(/[。；;）)]+$/, '');
            const password = line.match(/(?:提取码|访问码|密码)[:：=\s]*([a-z0-9]{4,6})/i);
            if (password && /^https?:\/\//i.test(link)) {
                try {
                    const url = new URL(link);
                    const key = matchCloud(link) === '115网盘' ? 'password' : 'pwd';
                    if (!url.searchParams.has(key)) url.searchParams.set(key, password[1]);
                    link = url.toString();
                } catch (_) { /* Invalid links are reported per row by the server. */ }
            }
            const title = line.slice(0, match.index).replace(/^[\s\d.、)]+|[\s:：]+$/g, '');
            return [complete({name: title, share_link: link}, index)];
        });
    }
    return {isValidLink, parse};
})();

if (typeof module !== 'undefined' && module.exports) module.exports = ResourceImport;
