/* Parameters and completion come from the same trusted registry as execution. */
(function (root) {
    'use strict';
    const types = {text:'str', integer:'int', float:'float', number:'int | float',
        boolean:'bool', list:'list', mapping:'dict', subtitles:'SubtitleTrack | ResourceRef',
        operations:'tuple[FilterOperation, ...]', color:'ColorValue', any:'object', data:'PythonValue'};
    function type(field) { return field.multiple ? 'list[' + (types[field.type] || field.type) + ']' : (types[field.type] || field.type); }
    function literal(v) { return v === null ? 'None' : v === true ? 'True' : v === false ? 'False' : JSON.stringify(v); }
    function signature(entry) {
        const args = entry.args.map(a => a.name + ': ' + type(a) + (!a.required ? ' = ' + literal(a.default) : ''));
        const keywordOnly = entry.args.findIndex(a => a.keyword_only);
        if (keywordOnly >= 0) args.splice(keywordOnly, 0, '*');
        const output = entry.outputs.length === 1 ? type(entry.outputs[0]) : 'dict';
        return 'ctx.' + entry.name + '(' + args.join(', ') + ') -> ' + output;
    }
    function complete(text, schema) {
        const m = /\b(ctx|inputs)\.([a-zA-Z_][\w]*(?:\.[a-zA-Z_\w]*)?|)$/.exec(text);
        if (!m) return [];
        const [head,prefix] = [m[1],m[2]];
        if (head === 'inputs') return schema.inputs.filter(p => p.name.startsWith(prefix)).map(p => ({name:p.name, detail:type(p)}));
        if (!prefix.includes('.')) return [...new Set(schema.api.map(p => p.name.split('.')[0]))]
            .filter(n => n.startsWith(prefix)).map(name => ({name, detail:'已启用插件能力'}));
        const [group,filter] = prefix.split('.');
        return schema.api.filter(e => e.name.startsWith(group+'.'+filter))
            .map(e => ({name:e.name.split('.')[1], detail:signature(e), doc:e.description, entry:e}));
    }
    function active(text, schema) {
        const tokens = /"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|#[^\n]*|\bctx\.[a-z_][\w]*\.[a-z_][\w]*\s*\(|[()[\]{},]/gi;
        let stack = [], m;
        while ((m = tokens.exec(text)) !== null) {
            const token = m[0];
            if (token.startsWith('ctx.')) stack.push({name:token.slice(4,token.lastIndexOf('(')).trim(), index:0, at:tokens.lastIndex});
            else if (['(', '[', '{'].includes(token)) stack.push(null);
            else if ([')', ']', '}'].includes(token)) stack.pop();
            else if (token === ',' && stack[stack.length-1]) {
                stack[stack.length-1].index++;
                stack[stack.length-1].at=tokens.lastIndex;
            }
        }
        const top=stack[stack.length-1], entry=top && schema.api.find(e => e.name===top.name);
        if (!entry) return null;
        const name=/^\s*([a-z_]\w*)\s*=/i.exec(text.slice(top.at));
        const index=name ? entry.args.findIndex(a => a.name===name[1]) : top.index;
        return {entry,index:Math.max(0, Math.min(index, entry.args.length-1))};
    }
    root.LexSchema = {type,signature,complete,active};
    if (typeof module !== 'undefined') module.exports=root.LexSchema;
})(globalThis);
