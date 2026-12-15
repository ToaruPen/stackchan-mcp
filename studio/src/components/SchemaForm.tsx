import { useEffect, useMemo, useState } from "react";
import type { JsonSchema } from "../api";

/**
 * Builds a form from a tool's JSON Schema. Optional fields left blank are
 * omitted from the arguments so the gateway applies its own defaults.
 */

type Kind = "string" | "enum" | "integer" | "number" | "boolean" | "json" | "enum-or-integer";

function kindOf(schema: JsonSchema): Kind {
  const alts = schema.oneOf ?? schema.anyOf;
  if (alts) {
    const hasEnum = alts.some((a) => a.enum);
    const hasInt = alts.some((a) => a.type === "integer" || a.type === "number");
    if (hasEnum && hasInt) return "enum-or-integer";
    if (hasEnum) return "enum";
  }
  if (schema.enum) return "enum";
  const type = Array.isArray(schema.type) ? schema.type.find((t) => t !== "null") : schema.type;
  switch (type) {
    case "integer":
      return "integer";
    case "number":
      return "number";
    case "boolean":
      return "boolean";
    case "string":
      return "string";
    default:
      return "json";
  }
}

function enumValues(schema: JsonSchema): unknown[] {
  if (schema.enum) return schema.enum;
  const alts = schema.oneOf ?? schema.anyOf ?? [];
  return alts.flatMap((a) => a.enum ?? []);
}

function numericBounds(schema: JsonSchema): { min?: number; max?: number } {
  if (schema.minimum !== undefined || schema.maximum !== undefined) return { min: schema.minimum, max: schema.maximum };
  const alt = (schema.oneOf ?? schema.anyOf ?? []).find((a) => a.type === "integer" || a.type === "number");
  return { min: alt?.minimum, max: alt?.maximum };
}

/** Raw form state: every field is kept as a string ("" = not set). */
export type FormState = Record<string, string>;

export function initialState(schema: JsonSchema, preset?: Record<string, unknown>): FormState {
  const state: FormState = {};
  for (const [key, prop] of Object.entries(schema.properties ?? {})) {
    const v = preset?.[key];
    if (v === undefined || v === null) {
      state[key] = "";
    } else if (kindOf(prop) === "json") {
      state[key] = JSON.stringify(v);
    } else {
      state[key] = String(v);
    }
  }
  return state;
}

/** Convert form state into tool arguments, or return field errors. */
export function buildArguments(schema: JsonSchema, state: FormState): { args: Record<string, unknown>; errors: Record<string, string> } {
  const args: Record<string, unknown> = {};
  const errors: Record<string, string> = {};
  const required = new Set(schema.required ?? []);
  for (const [key, prop] of Object.entries(schema.properties ?? {})) {
    const raw = (state[key] ?? "").trim();
    if (raw === "") {
      if (required.has(key)) errors[key] = "必須です";
      continue;
    }
    const kind = kindOf(prop);
    const { min, max } = numericBounds(prop);
    const checkRange = (n: number) => {
      if (min !== undefined && n < min) errors[key] = `${min} 以上にしてください`;
      if (max !== undefined && n > max) errors[key] = `${max} 以下にしてください`;
    };
    switch (kind) {
      case "integer": {
        const n = Number(raw);
        if (!Number.isInteger(n)) errors[key] = "整数を入れてください";
        else {
          checkRange(n);
          args[key] = n;
        }
        break;
      }
      case "number": {
        const n = Number(raw);
        if (!Number.isFinite(n)) errors[key] = "数値を入れてください";
        else {
          checkRange(n);
          args[key] = n;
        }
        break;
      }
      case "enum-or-integer": {
        if (enumValues(prop).includes(raw)) args[key] = raw;
        else if (Number.isInteger(Number(raw))) {
          checkRange(Number(raw));
          args[key] = Number(raw);
        } else errors[key] = "候補から選ぶか整数を入れてください";
        break;
      }
      case "boolean":
        args[key] = raw === "true";
        break;
      case "enum": {
        const match = enumValues(prop).find((v) => String(v) === raw);
        args[key] = match ?? raw;
        break;
      }
      case "json":
        try {
          args[key] = JSON.parse(raw);
        } catch {
          errors[key] = "JSON として読めません";
        }
        break;
      default:
        args[key] = raw;
    }
  }
  return { args, errors };
}

function FieldInput({ name, schema, value, onChange, required }: { name: string; schema: JsonSchema; value: string; onChange: (v: string) => void; required: boolean }) {
  const kind = kindOf(schema);
  const { min, max } = numericBounds(schema);
  const placeholder = schema.default !== undefined ? `既定: ${JSON.stringify(schema.default)}` : required ? "" : "未指定";

  if (kind === "boolean") {
    return (
      <select className="input" id={name} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{required ? "選んでください" : "未指定"}</option>
        <option value="true">true（有効）</option>
        <option value="false">false（無効）</option>
      </select>
    );
  }
  if (kind === "enum") {
    return (
      <select className="input" id={name} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{required ? "選んでください" : "未指定"}</option>
        {enumValues(schema).map((v) => (
          <option key={String(v)} value={String(v)}>
            {String(v)}
          </option>
        ))}
      </select>
    );
  }
  if (kind === "enum-or-integer") {
    const listId = `${name}-options`;
    return (
      <>
        <input className="input" id={name} list={listId} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />
        <datalist id={listId}>
          {enumValues(schema).map((v) => (
            <option key={String(v)} value={String(v)} />
          ))}
        </datalist>
      </>
    );
  }
  if (kind === "integer" || kind === "number") {
    const ranged = min !== undefined && max !== undefined && max - min <= 1000;
    return (
      <div className="range-row">
        {ranged && (
          <input
            type="range"
            min={min}
            max={max}
            step={kind === "integer" ? 1 : (max! - min!) / 100}
            value={value === "" ? String(schema.default ?? min) : value}
            onChange={(e) => onChange(e.target.value)}
          />
        )}
        <input
          className="input input-num"
          id={name}
          type="number"
          min={min}
          max={max}
          step={kind === "integer" ? 1 : "any"}
          value={value}
          placeholder={placeholder}
          onChange={(e) => onChange(e.target.value)}
        />
      </div>
    );
  }
  if (kind === "json") {
    return (
      <textarea className="input mono" id={name} rows={3} value={value} placeholder="JSON（例: [[255,0,0]]）" onChange={(e) => onChange(e.target.value)} />
    );
  }
  const long = (schema.description ?? "").length > 0 && /text|prompt|question/i.test(name);
  return long ? (
    <textarea className="input" id={name} rows={2} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />
  ) : (
    <input className="input" id={name} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />
  );
}

export function SchemaForm({
  schema,
  state,
  onChange,
  errors,
  hide = [],
}: {
  schema: JsonSchema;
  state: FormState;
  onChange: (next: FormState) => void;
  errors?: Record<string, string>;
  hide?: string[];
}) {
  const required = useMemo(() => new Set(schema.required ?? []), [schema]);
  const entries = Object.entries(schema.properties ?? {}).filter(([k]) => !hide.includes(k));
  if (entries.length === 0) return <p className="muted">引数はありません。</p>;
  return (
    <div className="schema-form">
      {entries.map(([key, prop]) => (
        <div className="field" key={key}>
          <label htmlFor={key}>
            <code>{key}</code>
            {required.has(key) && <span className="req">必須</span>}
          </label>
          <FieldInput name={key} schema={prop} value={state[key] ?? ""} required={required.has(key)} onChange={(v) => onChange({ ...state, [key]: v })} />
          {prop.description && <div className="hint">{prop.description}</div>}
          {errors?.[key] && <div className="field-error">{errors[key]}</div>}
        </div>
      ))}
    </div>
  );
}

/** Convenience hook that resets the form when the schema changes. */
export function useSchemaForm(schema: JsonSchema | undefined, preset?: Record<string, unknown>) {
  const [state, setState] = useState<FormState>({});
  useEffect(() => {
    setState(schema ? initialState(schema, preset) : {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [schema]);
  return [state, setState] as const;
}
