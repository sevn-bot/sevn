export function Provenance({ createdBy }: { createdBy: string }) {
  return <p className="text-sm text-zinc-400">Created by {createdBy}</p>;
}
