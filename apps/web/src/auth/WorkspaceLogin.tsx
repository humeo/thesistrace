import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button, buttonVariants } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { InputOTP, InputOTPSlot } from "../components/ui/input-otp";
import { PublicWordmark } from "../brand/PublicWordmark";
import { interfaceLocale, publicLanguageCode, useTranslation } from "../i18n";
import { useAuthRetry } from "./useAuthRetry";
import "./workspace-login.css";

const authCopy = {
  en: {
    home: "QAgentIs home", welcome: "Welcome", verification: "Enter verification code",
    google: "Continue with Google", or: "or", email: "Email address", continue: "Continue with email",
    delivery: "Enter the six-digit code sent to", edit: "Change email", expiry: "The code expires after 10 minutes.",
    code: "Verification code", submit: "Verify and continue", missing: "Didn’t get the email?", resend: "Resend code",
    retry: (seconds: number) => `Resend in ${seconds}s`, resent: "Code sent again.",
    termsLine: "By continuing, you agree to our", terms: "Terms of Service", and: "and", privacy: "Privacy Policy",
    sending: "Sending…", verifying: "Verifying…", invalid: "The code is incorrect or expired.",
    failure: "Authentication is temporarily unavailable. Try again.", googleError: "Google sign-in could not be completed. Try again.",
    limit: "Too many attempts. Try again shortly.",
  },
  "zh-CN": {
    home: "QAgentIs 首页", welcome: "欢迎使用", verification: "输入验证码",
    google: "使用 Google 继续", or: "或", email: "邮箱地址", continue: "使用邮箱继续",
    delivery: "输入发送到此邮箱的六位验证码", edit: "更改邮箱", expiry: "验证码发出后 10 分钟内有效。",
    code: "验证码", submit: "验证并继续", missing: "没收到邮件？", resend: "重新发送",
    retry: (seconds: number) => `${seconds} 秒后可重发`, resent: "已重新发送验证码",
    termsLine: "继续即表示你同意我们的", terms: "服务条款", and: "和", privacy: "隐私政策",
    sending: "正在发送…", verifying: "正在验证…", invalid: "验证码错误或已过期。",
    failure: "认证暂时不可用，请重试。", googleError: "Google 登录未完成，请重试。",
    limit: "尝试次数过多，请稍后再试。",
  },
};

type AuthError = "invalid" | "failure" | "googleError" | "limit";

export default function WorkspaceLogin() {
  useTranslation();
  const locale = interfaceLocale();
  const copy = authCopy[locale];
  const language = publicLanguageCode(locale);
  const query = window.location.search;
  const [email, setEmail] = useState("");
  const [recipient, setRecipient] = useState<string | null>(null);
  const [otp, setOtp] = useState("");
  const [pending, setPending] = useState<"send" | "verify" | null>(null);
  const [error, setError] = useState<AuthError | null>(() => new URLSearchParams(query).has("error") ? "googleError" : null);
  const [resent, setResent] = useState(false);
  const [sendRetryAt, setSendRetryAt] = useState(0);
  const [verifyRetryAt, setVerifyRetryAt] = useState(0);
  const sendRetry = useAuthRetry(sendRetryAt);
  const verifyRetry = useAuthRetry(verifyRetryAt);
  const emailInput = useRef<HTMLInputElement>(null);
  const codeInput = useRef<HTMLInputElement>(null);
  const title = recipient ? copy.verification : copy.welcome;

  useEffect(() => { document.title = `${title} · QAgentIs`; }, [title]);
  useEffect(() => { if (recipient) codeInput.current?.focus(); }, [recipient]);

  function editEmail() {
    setRecipient(null);
    setOtp("");
    setError(null);
    setResent(false);
    setSendRetryAt(0);
    window.requestAnimationFrame(() => emailInput.current?.focus());
  }

  async function authenticate(operation: "send" | "verify") {
    if (pending || (operation === "send" ? sendRetry : verifyRetry)) return;
    const address = (recipient ?? email).trim().toLowerCase();
    setPending(operation);
    setError(null);
    setResent(false);
    try {
      const response = await fetch(`/auth/email/${operation}${query}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(operation === "send" ? { email: address } : { email: address, code: otp }),
      });
      if (response.status === 429) {
        const seconds = Number(response.headers.get("Retry-After")) || 60;
        const deadline = Date.now() + seconds * 1_000;
        (operation === "send" ? setSendRetryAt : setVerifyRetryAt)(deadline);
        setError("limit");
      } else if (operation === "send" && response.status === 202) {
        setRecipient(address);
        setOtp("");
        setResent(Boolean(recipient));
        setSendRetryAt(Date.now() + 60_000);
        if (recipient) codeInput.current?.focus();
      } else if (operation === "verify" && response.status === 200) {
        const { returnPath } = await response.json();
        if (typeof returnPath !== "string" || !returnPath.startsWith("/") ||
            new URL(returnPath, window.location.origin).origin !== window.location.origin) {
          throw new Error("Invalid authentication destination");
        }
        window.location.replace(returnPath);
        return;
      } else {
        setError(operation === "verify" && response.status === 401 ? "invalid" : "failure");
      }
    } catch {
      setError("failure");
    }
    setPending(null);
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!recipient || otp.length === 6) void authenticate(recipient ? "verify" : "send");
  }

  return <main className="workspace-auth" aria-labelledby="workspace-auth-title">
    <div className="workspace-auth-column">
      <header className="workspace-auth-heading">
        <a href={`/?lang=${language}`} aria-label={copy.home}><PublicWordmark /></a>
        <h1 id="workspace-auth-title">{title}</h1>
      </header>
      <form onSubmit={submit} aria-label={title}>
        {recipient ? <>
          <div className="workspace-auth-delivery">
            <p>{copy.delivery}</p>
            <div className="workspace-auth-recipient">
              <span>{recipient}</span>
              <Button variant="link" type="button" onClick={editEmail} disabled={pending !== null}>{copy.edit}</Button>
            </div>
            <p id="workspace-code-expiry">{copy.expiry}</p>
          </div>
          <InputOTP className="workspace-auth-otp" length={6} value={otp} onValueChange={value => {
            setOtp(value.replace(/[^0-9]/g, ""));
            setError(null);
          }} aria-label={copy.code} aria-describedby="workspace-code-expiry" disabled={pending !== null}>
            {Array.from({ length: 6 }, (_, index) => <InputOTPSlot key={index}
              aria-label={`${copy.code} ${index + 1}`} aria-invalid={error === "invalid" || undefined}
              ref={index === 0 ? codeInput : undefined} />)}
          </InputOTP>
          <Button type="submit" className="workspace-auth-primary" disabled={otp.length !== 6 || pending !== null || verifyRetry > 0}>
            {pending === "verify" ? copy.verifying : copy.submit}
          </Button>
          <div className="workspace-auth-resend">
            {resent ? <span role="status">{copy.resent}</span> : <span>{copy.missing}</span>}
            <Button variant="link" type="button" onClick={() => void authenticate("send")} disabled={pending !== null || sendRetry > 0}>
              {pending === "send" ? copy.sending : sendRetry ? copy.retry(sendRetry) : copy.resend}
            </Button>
          </div>
        </> : <>
          <div className="workspace-auth-method">
            <a className={buttonVariants({ variant: "outline", className: "workspace-auth-google" })} href={`/auth/google${query}`}>
              <img src="/brand/google-sign-in.svg" alt="" width={16} height={16} />{copy.google}
            </a>
            <span>{copy.or}</span>
          </div>
          <Input type="email" className="workspace-auth-email" autoComplete="email" required maxLength={254}
            aria-label={copy.email} placeholder={copy.email} ref={emailInput} value={email}
            disabled={pending !== null} onChange={event => { setEmail(event.target.value); setError(null); }} />
          <Button type="submit" className="workspace-auth-primary" disabled={pending !== null || sendRetry > 0}>
            {pending === "send" ? copy.sending : copy.continue}
          </Button>
        </>}
        {error && <p className="workspace-auth-error" role="alert">{copy[error]}</p>}
      </form>
      <div className="workspace-auth-legal">
        <p>{copy.termsLine}</p>
        <p><a href={`/terms?lang=${language}`}>{copy.terms}</a> {copy.and} <a href={`/privacy?lang=${language}`}>{copy.privacy}</a></p>
      </div>
    </div>
  </main>;
}
