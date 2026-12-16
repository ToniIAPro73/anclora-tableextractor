import React, { useEffect, useState } from "react";
import { ArrowLeft, Eye, EyeOff } from "lucide-react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "@/lib/api";
import { BrandMark } from "@/components/BrandMark";
import { LangToggle } from "@/components/LangToggle";
import { ThemeToggle } from "@/components/ThemeToggle";
import { useLang } from "@/contexts/LangContext";
import { useAuth } from "@/contexts/AuthContext";

export default function Activate() {
  const { lang } = useLang();
  const en = lang === "en";
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const token = params.get("token") || "";
  const { setUser } = useAuth();

  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [validating, setValidating] = useState(true);
  const [invalid, setInvalid] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    if (!token) {
      setValidating(false);
      setInvalid(true);
      return;
    }
    api.get(`/auth/activation/validate?token=${encodeURIComponent(token)}`)
      .then(({ data }) => {
        if (active) setEmail(data.email || "");
      })
      .catch(() => {
        if (active) setInvalid(true);
      })
      .finally(() => {
        if (active) setValidating(false);
      });
    return () => { active = false; };
  }, [token]);

  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const { data } = await api.post("/auth/activate", { token, name, password });
      setUser(data);
      navigate("/upload");
    } catch (err) {
      setError(err?.response?.data?.detail || (en ? "Could not activate account." : "No se pudo activar la cuenta."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <main className="auth-shell">
      <div className="auth-top">
        <Link to="/login" className="auth-back"><ArrowLeft size={15} />{en ? "Back to sign in" : "Volver al acceso"}</Link>
        <div className="flex gap-2"><LangToggle /><ThemeToggle /></div>
      </div>
      <div className="auth-glow auth-glow-one" />
      <div className="auth-glow auth-glow-two" />
      <section className="auth-card">
        <div className="auth-card-header">
          <BrandMark className="auth-logo" />
          <div className="auth-divider" />
          <p>Anclora TableExtract</p>
        </div>
        {validating ? (
          <p className="text-sm opacity-75">{en ? "Validating invitation…" : "Validando invitación…"}</p>
        ) : invalid ? (
          <div role="alert" className="auth-error">
            {en ? "This activation link is invalid or has expired." : "Este enlace de activación no es válido o ha caducado."}
          </div>
        ) : (
          <form onSubmit={submit} className="auth-form">
            <label htmlFor="act-email">{en ? "Invited email" : "Correo invitado"}</label>
            <input id="act-email" type="email" value={email} readOnly />
            <label htmlFor="act-name">{en ? "Name" : "Nombre"}</label>
            <input id="act-name" type="text" value={name} onChange={(e) => setName(e.target.value)} placeholder={en ? "Your name" : "Tu nombre"} />
            <label htmlFor="act-pass">{en ? "Password (min. 12 chars)" : "Contraseña (mín. 12 caracteres)"}</label>
            <div className="auth-password">
              <input id="act-pass" type={show ? "text" : "password"} required minLength={12} value={password} onChange={(e) => setPassword(e.target.value)} />
              <button type="button" onClick={() => setShow(!show)} aria-label={show ? "Hide" : "Show"}>
                {show ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
            {error && <div role="alert" className="auth-error">{error}</div>}
            <button className="auth-submit" disabled={busy}>
              {busy ? (en ? "Activating…" : "Activando…") : (en ? "Activate account" : "Activar cuenta")}
            </button>
          </form>
        )}
      </section>
    </main>
  );
}
