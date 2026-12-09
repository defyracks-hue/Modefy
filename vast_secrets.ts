export const SECRET_MASK = "••••";

function isSecretKey(key: string): boolean {
  const normalized = key.toLowerCase().replace(/[^a-z0-9]/g, "");
  return (
    normalized.endsWith("token") ||
    normalized.endsWith("secret") ||
    normalized.endsWith("password") ||
    normalized.endsWith("apikey") ||
    normalized.endsWith("accesskey") ||
    normalized.endsWith("privatekey")
  );
}

export function maskVastSecrets(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(maskVastSecrets);
  if (value && typeof value === "object") {
    const copy: Record<string, unknown> = {};
    for (const [key, nested] of Object.entries(value as Record<string, unknown>)) {
      const secret = isSecretKey(key) && nested !== null && nested !== undefined;
      copy[key] = secret ? SECRET_MASK : maskVastSecrets(nested);
    }
    return copy;
  }
  return value;
}

const SECRET_KEY_NAMES = "api[_-]?token|api[_-]?key|access[_-]?key|private[_-]?key|token|secret|password";

// JSON is masked structurally; a malformed payload is redacted textually so a
// truncated object still cannot print a secret.
export function maskVastOutput(text: string): string {
  const trimmed = text.trim();
  if (!trimmed) return trimmed;
  try {
    return JSON.stringify(maskVastSecrets(JSON.parse(trimmed)));
  } catch {}
  return trimmed
    .replace(
      new RegExp(`("(?:[^"\\\\]*?(?:${SECRET_KEY_NAMES}))"\\s*:\\s*)("(?:[^"\\\\]|\\\\.)*"|-?\\d+(?:\\.\\d+)?|true|false|null)`, "gi"),
      `$1"${SECRET_MASK}"`,
    )
    .replace(
      new RegExp(`((?:["']?(?:${SECRET_KEY_NAMES})["']?\\s*[=:]\\s*))("[^"]*"|'[^']*'|[^\\s,;"'}]+)`, "gi"),
      `$1"${SECRET_MASK}"`,
    );
}
