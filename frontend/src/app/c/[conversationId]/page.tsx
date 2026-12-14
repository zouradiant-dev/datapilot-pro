import { notFound } from "next/navigation";
import { ChatWorkspace } from "@/components/chat/chat-workspace";

export default async function ConversationPage({ params }: { params: Promise<{ conversationId: string }> }) {
  const { conversationId } = await params;
  if (!/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(conversationId)) notFound();
  return <ChatWorkspace id={conversationId} key={conversationId} />;
}
