// Identify known partner slugs.
export const PARTNER_SLUGS = Object.freeze(["joe", "dell"]);

export function isKnownPartner(slug: unknown): boolean {
  return PARTNER_SLUGS.some((partner) => slug === partner);
}
