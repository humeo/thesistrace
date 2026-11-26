import { z } from "zod/v3";
import { ResearchError } from "./errors.mjs";

const sentiments = {
  very_unhappy: "很不满意",
  unhappy: "不太满意",
  neutral: "还可以",
  happy: "很喜欢",
};
const feedback = z.object({
  request_id: z.string().uuid(),
  text: z.string().trim().max(4000),
  sentiment: z.enum(["very_unhappy", "unhappy", "neutral", "happy"]).nullable(),
}).strict().refine(value => Boolean(value.text || value.sentiment));

export function mountFeedback(app) {
  app.post("/api/workspace/feedback", async c => {
    const parsed = feedback.safeParse(await c.req.json().catch(() => null));
    if (!parsed.success) throw new ResearchError("INVALID_INPUT", "Write feedback or select a sentiment");
    const {RESEND_API_KEY, RESEND_FROM_EMAIL} = c.env;
    const unavailable = () => new ResearchError("TEMPORARILY_UNAVAILABLE", "Feedback could not be delivered");
    if (!RESEND_API_KEY || !RESEND_FROM_EMAIL) throw unavailable();

    const {subject, email} = c.get("actor");
    const {request_id, text, sentiment} = parsed.data;
    const lines = [
      email && `账户邮箱：${email}`,
      sentiment && `使用感受：${sentiments[sentiment]}`,
      text,
    ].filter(Boolean);
    const response = await fetch("https://api.resend.com/emails", {
      method: "POST",
      headers: {
        Authorization: `Bearer ${RESEND_API_KEY}`,
        "Content-Type": "application/json",
        "Idempotency-Key": `workspace-feedback/${subject}/${request_id}`,
      },
      body: JSON.stringify({
        from: RESEND_FROM_EMAIL, to: ["support@qagentis.com"],
        subject: "QAgentis · 意见反馈", text: lines.join("\n\n"),
      }),
      redirect: "error",
      signal: AbortSignal.timeout(5000),
    }).catch(() => { throw unavailable(); });
    if (!response.ok) throw unavailable();
    return c.body(null, 204);
  });
}
