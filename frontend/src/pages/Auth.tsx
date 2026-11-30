import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useMutation } from "@tanstack/react-query";
import { ArrowRight, Loader2, MailCheck } from "lucide-react";
import { apiPost } from "@/lib/api";
import { beginSession } from "@/lib/session";
import { errMsg } from "@/lib/format";
import type { User } from "@/lib/types";
import { Logo } from "@/components/AppShell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export default function AuthPage({ mode }: { mode: "login" | "signup" }) {
  const navigate = useNavigate();
  const isLogin = mode === "login";
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [verificationPending, setVerificationPending] = useState(false);

  const loginMutation = useMutation({
    mutationFn: () => apiPost<User>("/auth/login", { email, password }),
    onSuccess: () => { beginSession(); navigate("/dashboard"); },
  });
  const signupMutation = useMutation({
    mutationFn: () => apiPost<{ok: boolean}>("/auth/signup", { name, email, password }),
    onSuccess: () => setVerificationPending(true),
  });
  const verifyMutation = useMutation({
    mutationFn: () => apiPost<User>("/auth/verify-otp", { email, code }),
    onSuccess: () => { beginSession(); navigate("/dashboard"); },
  });
  const resendMutation = useMutation({
    mutationFn: () => apiPost<{ok: boolean}>("/auth/resend-otp", { email }),
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (verificationPending) verifyMutation.mutate();
    else if (isLogin) loginMutation.mutate();
    else signupMutation.mutate();
  };
  const pending = loginMutation.isPending || signupMutation.isPending || verifyMutation.isPending;
  const error = loginMutation.error || signupMutation.error || verifyMutation.error || resendMutation.error;

  return (
    <div className="grid min-h-screen bg-background lg:grid-cols-2">
      <div className="relative hidden overflow-hidden border-r border-border bg-sidebar p-12 lg:flex lg:flex-col">
        <div className="pointer-events-none absolute inset-0 dot-grid opacity-40" />
        <div className="pointer-events-none absolute -left-24 bottom-0 size-[480px] rounded-full bg-blue-600/15 blur-[110px]" />
        <Logo className="relative" />
        <div className="relative mt-auto max-w-md">
          <h2 className="font-heading text-[34px] font-bold leading-tight text-foreground">
            {isLogin ? "Welcome back. Your pipeline missed you." : "Launch your first campaign in minutes."}
          </h2>
          <p className="mt-4 text-muted-foreground">
            Sequences, sender rotation, open & click tracking and a unified inbox — running on mailboxes you own.
          </p>
          <div className="mt-10 grid grid-cols-3 gap-3">
            {[[ "340k+", "emails sent" ], [ "47%", "avg open rate" ], [ "8.1%", "avg reply rate" ]].map(([v, l]) => (
              <div key={l} className="rounded-xl border border-border bg-panel/80 p-4 backdrop-blur">
                <p className="font-mono text-xl font-semibold text-foreground">{v}</p>
                <p className="mt-1 text-xs text-muted-foreground">{l}</p>
              </div>
            ))}
          </div>
        </div>
      </div>
      <div className="flex items-center justify-center px-5 py-12">
        <div className="w-full max-w-sm animate-fade-up">
          <div className="lg:hidden"><Logo /></div>
          {verificationPending ? (
            <>
              <div className="mt-8 flex size-12 items-center justify-center rounded-xl bg-cyan/10 text-cyan"><MailCheck className="size-6" /></div>
              <h1 className="mt-6 font-heading text-[28px] font-bold text-foreground">Verify your email</h1>
              <p className="mt-2 text-sm text-muted-foreground">We sent a 6-digit code to <strong className="text-foreground">{email}</strong>. The code expires in 10 minutes.</p>
            </>
          ) : (
            <>
              <h1 className="mt-8 font-heading text-[28px] font-bold text-foreground lg:mt-0" data-testid="auth-title">{isLogin ? "Log in" : "Create your account"}</h1>
              <p className="mt-1.5 text-sm text-muted-foreground">{isLogin ? "Enter your credentials to access your workspace." : "Verify your work email to finish creating your account."}</p>
            </>
          )}
          <form onSubmit={submit} className="mt-8 space-y-4" data-testid="auth-form">
            {!isLogin && !verificationPending && (
              <div className="space-y-1.5"><Label htmlFor="name">Full name</Label><Input id="name" value={name} onChange={(e) => setName(e.target.value)} required placeholder="Alex Morgan" className="h-10" data-testid="auth-name-input" /></div>
            )}
            {(!verificationPending || true) && (
              <div className="space-y-1.5"><Label htmlFor="email">Work email</Label><Input id="email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required disabled={verificationPending} placeholder="you@company.com" className="h-10" data-testid="auth-email-input" /></div>
            )}
            {!verificationPending ? (
              <div className="space-y-1.5"><Label htmlFor="password">Password</Label><Input id="password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required minLength={6} placeholder="••••••••" className="h-10" data-testid="auth-password-input" /></div>
            ) : (
              <div className="space-y-1.5"><Label htmlFor="otp">6-digit verification code</Label><Input id="otp" inputMode="numeric" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))} required minLength={6} maxLength={6} placeholder="000000" className="h-12 text-center font-mono text-xl tracking-[0.5em]" /></div>
            )}
            {error && <p className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-300" data-testid="auth-error">{errMsg(error, "Could not complete request")}</p>}
            <Button type="submit" className="h-10 w-full" disabled={pending || (verificationPending && code.length !== 6)} data-testid="auth-submit-button">
              {pending ? <Loader2 className="size-4 animate-spin" /> : <>{verificationPending ? "Verify email" : isLogin ? "Log in" : "Send verification code"} <ArrowRight className="size-4" /></>}
            </Button>
          </form>
          {verificationPending && <div className="mt-5 text-center text-sm text-muted-foreground"><button type="button" onClick={() => resendMutation.mutate()} disabled={resendMutation.isPending} className="font-medium text-cyan hover:underline">{resendMutation.isPending ? "Sending…" : "Resend code"}</button><button type="button" onClick={() => { setVerificationPending(false); setCode(""); }} className="ml-4 hover:text-foreground">Change email</button></div>}
          {!verificationPending && <p className="mt-6 text-center text-sm text-muted-foreground">{isLogin ? "New to Rohence Flow? " : "Already have an account? "}<Link to={isLogin ? "/signup" : "/login"} className="font-medium text-cyan hover:underline" data-testid="auth-switch-link">{isLogin ? "Create an account" : "Log in"}</Link></p>}
        </div>
      </div>
    </div>
  );
}
