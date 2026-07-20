/**
 * Request layer (path 2): route the generated ``Api.ts`` method names to our
 * FastAPI backend via a native-fetch executor + an endpoint map, instead of
 * regenerating the swagger client. ``apiRequest`` keeps the exact signature the
 * 93 call sites already use, so no call site or ``Api.ts`` changes.
 *
 * Response contract preserved: ``onSuccess`` receives ``{code, message, data}``
 * with ``code === 0`` on success (matching the Go backend's ``web.Resp``). Our
 * REST endpoints return plain JSON/arrays; the executor wraps them into that
 * envelope and applies any per-endpoint ``transform`` (e.g. ``{rows}`` ->
 * ``{tasks}``) so the frontend's ``resp.data.*`` reads keep working.
 *
 * Unmapped methods (domains that depend on the agent-compose VM runtime, or not
 * yet ported) resolve to a clean ``{code: -1, message: "not implemented"}``
 * envelope routed through ``onError`` — the portal boots and implemented pages
 * work; dormant surfaces degrade gracefully instead of throwing.
 */
import { toast } from 'sonner';
import i18n from '@/i18n';
import { resolveEndpoint, type HttpVerb } from '@/api/endpointMap';

function requestText(key: string, options?: Record<string, unknown>): string {
  return String(i18n.t(`requestUtils.${key}`, options));
}

function getRequestErrorMessage(error: unknown): string {
  const errorLike = error as { error?: { message?: string }; message?: string };
  return errorLike.error?.message || errorLike.message || requestText('errors.network');
}

interface Envelope {
  code: number;
  message: string;
  data: any;
}

/** Build a query string from a params object, skipping null/undefined. */
function toQuery(params: Record<string, any>): string {
  const usp = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value === undefined || value === null) continue;
    usp.append(key, String(value));
  }
  const s = usp.toString();
  return s ? `?${s}` : '';
}

/**
 * Execute one mapped request with native fetch. Returns a normalized envelope.
 * Never throws for HTTP-level errors — those become ``{code!==0}`` envelopes so
 * the existing ``resp.code === 0`` checks at call sites handle them uniformly.
 * A 401 is re-thrown as the raw ``Response`` so ``apiRequest`` can redirect.
 */
async function executeMapped(
  method: HttpVerb,
  url: string,
  params: Record<string, any>,
  formData: Record<string, any> | null,
): Promise<Envelope> {
  const hasBody = method === 'POST' || method === 'PUT';
  const finalUrl = hasBody ? url : `${url}${toQuery(params)}`;
  const init: RequestInit = {
    method,
    credentials: 'include', // C-side session cookie
    headers: { 'Content-Type': 'application/json' },
  };
  if (hasBody) {
    init.body = JSON.stringify(formData ?? params ?? {});
  }

  const response = await fetch(finalUrl, init);
  if (response.status === 401) {
    // Surface to apiRequest for the login redirect (mirrors prior behavior).
    throw response;
  }

  let body: any = null;
  const text = await response.text();
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = text;
    }
  }

  if (!response.ok) {
    const message =
      (body && (body.detail || body.message)) || requestText('errors.network');
    return { code: response.status || -1, message: String(message), data: null };
  }
  return { code: 0, message: '', data: body };
}

export const apiRequest = async (
  apiMethodName: string,
  params: Record<string, any> = {},
  extrax: string[] = [],
  onSuccess?: (data: any) => void,
  onError?: (error: Error) => void,
  formData: Record<string, any> | null = null
): Promise<void> => {
  try {
    const resolved = resolveEndpoint(apiMethodName, extrax);

    // Unmapped: domain not ported / depends on the external VM runtime. Emit a
    // clean envelope so callers' ``code !== 0`` branch handles it; do not throw.
    if (!resolved) {
      const message = requestText('errors.methodMissing', { method: apiMethodName });
      if (onError) {
        onError(new Error(message));
      } else if (onSuccess) {
        onSuccess({ code: -1, message, data: null });
      }
      console.warn(`[apiRequest] unmapped method: ${apiMethodName}`);
      return;
    }

    const envelope = await executeMapped(
      resolved.spec.method,
      resolved.url,
      params,
      formData,
    );

    if (envelope.code === 0 && resolved.spec.transform) {
      envelope.data = resolved.spec.transform(envelope.data);
    }

    if (onSuccess) {
      onSuccess(envelope);
    }
    return;
  } catch (e) {
    if (e instanceof Response && e.status === 401) {
      if (
        window.location.pathname.includes('/console') ||
        window.location.pathname.includes('/manager')
      ) {
        window.location.href = '/login';
      }
      return;
    }

    if (onError) {
      onError(e as Error);
    } else {
      toast.error(requestText('toast.requestFailed', {
        method: apiMethodName,
        message: getRequestErrorMessage(e),
      }));
    }

    console.log(`${apiMethodName} request failed:`, e);
  }
};
