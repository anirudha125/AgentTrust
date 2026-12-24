import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

function safeUrl(value: string) {
  if (!/^https?:\/\//i.test(value)) return undefined
  try {
    const url = new URL(value)
    if (!url.username && !url.password) return url.href
  } catch {
    return undefined
  }
}

export function AssistantMarkdown({ text }: { text: string }) {
  return <div className="bubble assistant-markdown">
    <Markdown
      remarkPlugins={[remarkGfm]}
      skipHtml
      disallowedElements={['img']}
      urlTransform={safeUrl}
      components={{
        a: ({ href, children }) => href
          ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>
          : <span>{children}</span>,
        table: ({ children }) => <div className="markdown-table"><table>{children}</table></div>,
      }}
    >{text}</Markdown>
  </div>
}
