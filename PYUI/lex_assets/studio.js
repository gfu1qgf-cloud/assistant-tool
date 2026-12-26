'use strict';
require.config({paths:{vs:'vendor/vs'}});
require(['vs/editor/editor.main'], function () {
    new QWebChannel(qt.webChannelTransport, function (channel) {
        const bridge=channel.objects.lex;
        let schema={api:[],inputs:[]};
        const editor=monaco.editor.create(document.getElementById('editor'),{
            language:'python',theme:'vs-dark',automaticLayout:true,minimap:{enabled:false},
            tabSize:4,insertSpaces:true,fontSize:15,scrollBeyondLastLine:false,wordBasedSuggestions:'matchingDocuments'
        });
        const base=(model,pos)=>model.getValueInRange({
            startLineNumber:Math.max(1,pos.lineNumber-20),startColumn:1,endLineNumber:pos.lineNumber,endColumn:pos.column});
        const components=LexSchema;
        monaco.languages.registerCompletionItemProvider('python',{
            triggerCharacters:['.'],
            provideCompletionItems(model,pos) {
                const found=components.complete(base(model,pos),schema);
                const word=model.getWordUntilPosition(pos), range=new monaco.Range(pos.lineNumber,word.startColumn,pos.lineNumber,word.endColumn);
                return {suggestions:found.map(x=>({label:x.name,detail:x.detail,documentation:x.doc||'',
                    kind:x.entry?monaco.languages.CompletionItemKind.Function:monaco.languages.CompletionItemKind.Field,
                    insertText:x.name,range}))};
            }
        });
        monaco.languages.registerSignatureHelpProvider('python',{
            signatureHelpTriggerCharacters:['(', ','],signatureHelpRetriggerCharacters:[',', '='],
            provideSignatureHelp(model,pos) {
                const v=components.active(base(model,pos),schema);
                if(!v) return null;
                return {value:{activeSignature:0,activeParameter:v.index,signatures:[{
                    label:components.signature(v.entry),documentation:v.entry.description,
                    parameters:v.entry.args.map(a=>({label:a.name+': '+components.type(a),documentation:a.description+
                        (a.choices.length?' · '+a.choices.join(' / '):'')}))}]},dispose(){}};
            }
        });
        bridge.load.connect((source,raw) => {schema=JSON.parse(raw); editor.setValue(source);});
        bridge.updateSchema.connect(raw => {schema=JSON.parse(raw);});
        bridge.problem.connect((line,message) => {
            monaco.editor.setModelMarkers(editor.getModel(),'lex',line>0 ? [{startLineNumber:line,endLineNumber:line,
                startColumn:1,endColumn:editor.getModel().getLineMaxColumn(line),message,severity:monaco.MarkerSeverity.Error}] : []);
            if(line>0) {editor.revealLineInCenter(line); editor.setPosition({lineNumber:line,column:1});}
        });
        const action = (name) => {bridge.edited(editor.getValue()); bridge.command(name);};
        bridge.action.connect(action);
        editor.onDidChangeModelContent(() => bridge.edited(editor.getValue()));
        editor.addAction({id:'lex.save',label:'LEX：保存到节点',keybindings:[monaco.KeyMod.CtrlCmd|monaco.KeyCode.KeyS],
            run:()=>action('save')});
        editor.addAction({id:'lex.run',label:'LEX：试跑（只读）',keybindings:[monaco.KeyCode.F5],
            run:()=>action('run')});
        window.lexEditor=editor;
        bridge.ready();
    });
});
