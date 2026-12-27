"use client";

import { useId, useState } from "react";
import { cx, Icon, IconButton } from "./base";

export interface TextFieldProps extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "onChange" | "value"> {
  label: string;
  hint?: string;
  /** Nama isinya di tombol lihat, bila bukan password. */
  what?: string;
  value: string;
  onChange: (value: string) => void;
}
/** Kolom teks. Password punya tombol untuk melihat isinya. */
export function TextField({ label, hint, what = "password", value, onChange, type = "text", className, disabled, ...rest }: TextFieldProps) {
  const id = useId();
  const [shown, setShown] = useState(false);
  const secret = type === "password";
  return (
    <div className={cx("nx-field", className)}>
      <label htmlFor={id} className="label">
        {label}
      </label>
      <div className="nx-text-box">
        <input
          id={id}
          type={secret && shown ? "text" : type}
          value={value}
          disabled={disabled}
          onChange={(e) => onChange(e.target.value)}
          aria-describedby={hint ? `${id}h` : undefined}
          {...rest}
        />
        {secret ? (
          <IconButton
            variant="ghost"
            icon={shown ? "eye-off" : "eye"}
            label={shown ? `Sembunyikan ${what}` : `Lihat ${what}`}
            disabled={disabled}
            onClick={() => setShown(!shown)}
          />
        ) : null}
      </div>
      {hint ? (
        <span id={`${id}h`} className="caption nx-muted">
          {hint}
        </span>
      ) : null}
    </div>
  );
}

export function Select({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
}) {
  return (
    <span className="nx-select">
      <select aria-label={label} value={value} onChange={(e) => onChange(e.target.value)}>
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
      <Icon name="down" size={16} />
    </span>
  );
}

export function TextArea({
  label,
  value,
  onChange,
  ...rest
}: Omit<React.TextareaHTMLAttributes<HTMLTextAreaElement>, "onChange" | "value"> & {
  label: string;
  value: string;
  onChange: (value: string) => void;
}) {
  const id = useId();
  return (
    <div className="nx-field">
      <label htmlFor={id} className="label">
        {label}
      </label>
      <textarea id={id} className="nx-area" spellCheck={false} autoCapitalize="none" value={value} onChange={(e) => onChange(e.target.value)} {...rest} />
    </div>
  );
}
