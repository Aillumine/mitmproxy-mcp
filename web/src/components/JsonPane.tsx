import { json } from '@codemirror/lang-json';
import { openSearchPanel, search, SearchQuery, setSearchQuery } from '@codemirror/search';
import { oneDark } from '@codemirror/theme-one-dark';
import { Decoration, EditorView, MatchDecorator, ViewPlugin, type DecorationSet, type ViewUpdate } from '@codemirror/view';
import CodeMirror, { EditorState, type ReactCodeMirrorRef } from '@uiw/react-codemirror';
import { useEffect, useMemo, useRef, useState } from 'react';
import JsonView from 'react18-json-view';
import 'react18-json-view/src/style.css';
import 'react18-json-view/src/dark.css';
import { prettyLooseJson, URL_PATTERN, urlAtOffset } from '../format';

// Cmd (mac) / Ctrl + click on a URL inside the JSON opens it in a new tab —
// the readonly editor has no other use for a modified click.
//
// JSON 里对着链接 Cmd(mac)/Ctrl + 点击直接在新标签打开；
// 只读编辑器本来也不需要响应带修饰键的点击。
// Mark every URL so holding cmd/ctrl can underline it and show a pointer —
// without the hint the modified click is invisible.
//
// 给每个链接打标记，按住 cmd/ctrl 时加下划线和手型光标；
// 没有这个提示，用户根本看不出哪里能点。
const urlMatcher = new MatchDecorator({
  regexp: new RegExp(URL_PATTERN.source, 'g'),
  decoration: Decoration.mark({ class: 'cm-url' }),
});

const urlHighlight = ViewPlugin.fromClass(
  class {
    decorations: DecorationSet;

    constructor(view: EditorView) {
      this.decorations = urlMatcher.createDeco(view);
    }

    update(update: ViewUpdate) {
      this.decorations = urlMatcher.updateDeco(update, this.decorations);
    }
  },
  { decorations: (plugin) => plugin.decorations },
);

const openUrlOnModClick = EditorView.domEventHandlers({
  mousedown(event, view) {
    if (!event.metaKey && !event.ctrlKey) return false;
    const pos = view.posAtCoords({ x: event.clientX, y: event.clientY });
    if (pos == null) return false;
    const line = view.state.doc.lineAt(pos);
    const url = urlAtOffset(line.text, pos - line.from);
    if (!url) return false;
    event.preventDefault();
    window.open(url, '_blank', 'noopener,noreferrer');
    return true;
  },
});

type JsonPaneProps = {
  raw: string;
};

// Browser find misses lines outside the rendered viewport. Search the editor
// document and let a read-only body receive the find shortcut after selection.
//
// 浏览器查找会漏掉视口外的行。正文查找使用编辑器里的全文，并让只读正文在选词后可以接收查找快捷键。
const bodyExtensions = [
  search({ top: true }),
  EditorView.contentAttributes.of({ tabindex: '0' }),
  EditorState.phrases.of({
    Find: '查找正文', next: '下一个', previous: '上一个', all: '选中全部',
    'match case': '区分大小写', regexp: '正则', 'by word': '全词', close: '关闭',
  }),
];

function openBodySearch(view: EditorView, selected: string) {
  openSearchPanel(view);
  if (selected) {
    view.dispatch({ effects: setSearchQuery.of(new SearchQuery({ search: selected, literal: true })) });
  }
}

export function JsonPane({ raw }: JsonPaneProps) {
  const parsed = useMemo(() => prettyLooseJson(raw), [raw]);
  const [formatted, setFormatted] = useState(true);
  const [copied, setCopied] = useState(false);
  const [modHeld, setModHeld] = useState(false);
  const pane = useRef<HTMLDivElement>(null);
  const editor = useRef<ReactCodeMirrorRef>(null);
  const pendingSearch = useRef<string | null>(null);
  const extensions = useMemo(() => [
    ...bodyExtensions,
    ...(parsed.ok ? [urlHighlight, openUrlOnModClick] : []),
    ...(parsed.ok && !parsed.prefix ? [json()] : []),
  ], [parsed]);

  useEffect(() => {
    setFormatted(true);
  }, [raw]);

  useEffect(() => {
    const sync = (event: KeyboardEvent) => setModHeld(event.metaKey || event.ctrlKey);
    const clear = () => setModHeld(false);
    window.addEventListener('keydown', sync);
    window.addEventListener('keyup', sync);
    window.addEventListener('blur', clear);
    return () => {
      window.removeEventListener('keydown', sync);
      window.removeEventListener('keyup', sync);
      window.removeEventListener('blur', clear);
    };
  }, []);

  function findInBody() {
    const view = editor.current?.view;
    if (view) {
      const { from, to } = view.state.selection.main;
      openBodySearch(view, view.state.sliceDoc(from, to));
      return;
    }

    // A collapsed tree omits child nodes. Carry its selection into the full text.
    //
    // 树形视图会折叠子节点，先保留选词，再到完整文本中查找。
    const selection = window.getSelection();
    pendingSearch.current = selection && pane.current?.contains(selection.anchorNode) &&
      pane.current.contains(selection.focusNode) ? selection.toString() : '';
    setFormatted(true);
  }

  const pretty = parsed.text;

  async function copy() {
    try {
      await navigator.clipboard.writeText(pretty);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div
      ref={pane}
      className={modHeld ? 'json-pane mod-held' : 'json-pane'}
      onKeyDownCapture={(event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'f' && !event.shiftKey && !event.altKey) {
          event.preventDefault();
          event.stopPropagation();
          findInBody();
        }
      }}
    >
      <div className="json-pane-toolbar">
        <button
          type="button"
          onMouseDown={(event) => event.preventDefault()}
          onClick={findInBody}
        >
          查找正文
        </button>
        {parsed.ok && (
          <button
            type="button"
            aria-pressed={formatted}
            onClick={() => setFormatted((on) => !on)}
          >
            {formatted ? 'Tree' : 'Format'}
          </button>
        )}
        <button type="button" onClick={() => void copy()}>
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      {formatted || !parsed.ok ? (
        <CodeMirror
          ref={editor}
          onCreateEditor={(view) => {
            if (pendingSearch.current !== null) {
              openBodySearch(view, pendingSearch.current);
              pendingSearch.current = null;
            }
          }}
          value={pretty}
          readOnly
          editable={false}
          theme={oneDark}
          extensions={extensions}
          basicSetup={{
            highlightActiveLine: false,
            highlightActiveLineGutter: false,
          }}
        />
      ) : (
        <>
          {parsed.prefix ? <p className="mono muted json-pane-prefix">{parsed.prefix}</p> : null}
          <JsonView
            src={parsed.value}
            theme="a11y"
            dark
            collapsed={2}
            enableClipboard={false}
            matchesURL
            urlRegExp={/^https?:\/\/\S+$/}
          />
        </>
      )}
    </div>
  );
}
