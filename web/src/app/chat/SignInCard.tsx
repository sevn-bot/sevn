import { providerLink } from "../secrets/SecretFieldCard.tsx";

export function SignInCard({
  runtime,
  url,
  code,
  status,
}: {
  runtime: string;
  url?: string;
  code?: string;
  status: "pending" | "complete" | "failed";
}) {
  const link = providerLink(url);
  return (
    <section className="space-y-2 rounded-lg border p-3">
      {status === "complete" ? <p>{runtime} is signed in.</p> : null}
      {status === "failed" ? (
        <p role="alert">Could not sign in to {runtime}.</p>
      ) : null}
      {status === "pending" ? (
        <>
          <p>Sign in to {runtime}</p>
          {link ? (
            <a href={link} target="_blank" rel="noreferrer">
              Open sign-in page
            </a>
          ) : null}
          {code ? <code>{code}</code> : null}
        </>
      ) : null}
    </section>
  );
}
