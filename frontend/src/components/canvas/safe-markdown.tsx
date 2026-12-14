import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

export function SafeMarkdown({ children }: { children: string }) {
  return <div className="report-markdown">
    <ReactMarkdown skipHtml remarkPlugins={[remarkGfm]} disallowedElements={["img", "video", "audio"]}
      components={{
        a: ({ children: label }) => <span>{label}</span>,
        table: ({ children: content }) => <div className="table-wrap"><table className="data-table">{content}</table></div>,
      }}>{children}</ReactMarkdown>
  </div>;
}

export function PlainText({ children }: { children: string }) {
  return <p className="break-words whitespace-pre-wrap">{children}</p>;
}
