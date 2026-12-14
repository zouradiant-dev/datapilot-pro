import { ApiError } from "./api";
import type { MetricId, MetricRequest } from "./types";

export const metricLabels: Record<MetricId, string> = {
  paid_invoice_revenue: "已支付账单收入（非 MRR）",
  customer_churn: "客户流失率",
  subscription_churn: "订阅流失率",
  active_subscriptions: "活跃订阅",
  usage: "产品使用量",
  mrr: "MRR（未实现配方）",
  pos_receipt_total: "实收合计",
  pos_refund_total: "退款合计",
  pos_receipt_less_refunds: "扣除退款后实收",
  pos_order_amount: "订单金额",
  pos_order_count: "订单数",
  pos_ordinary_receipt: "普通收款",
  pos_member_recharge: "会员充值",
  pos_member_spend: "会员消费",
  pos_received_orders: "收衣订单数",
  pos_picked_up_orders: "取衣订单数",
};

export function timeLabel(request: MetricRequest): string {
  return request.window
    ? `${request.window.start} 至 ${request.window.end_exclusive}（结束不含）`
    : request.as_of ? `截至 ${request.as_of}` : "未指定时间";
}

export const shortId = (id: string) => id.slice(0, 8);

export function displayDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Singapore", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(new Date(value));
}

export const errorText = (error: unknown) => error instanceof ApiError ? `${error.info.code} · ${error.message}` :
  error instanceof TypeError ? "连接中断。请检查连接与原请求状态。" :
  error instanceof Error ? error.message : "请求暂时无法完成。";

export function validQuestion(text: string, limit: number): boolean {
  return !!text.trim() && Array.from(text).length <= limit && !/[\u0000\uD800-\uDFFF]/u.test(text);
}
