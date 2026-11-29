/**
 * @file looseProductPricing.ts
 * @description Helper utilities for detecting loose products and standardizing retail pricing configurations.
 */

const LOOSE_KEYWORDS = [
  'sugar', 'rice', 'dal', 'atta', 'wheat', 'oil', 'potato', 'onion', 'tomato',
  'pulse', 'flour', 'salt', 'chilli', 'mirchi', 'turmeric', 'haldi', 'jeera',
  'cumin', 'grain', 'spice', 'ginger', 'garlic', 'coriander', 'mustard', 'gram',
  'besan', 'maida', 'sooji', 'rava', 'paneer', 'ghee'
];

const LOOSE_MEASURES = new Set([
  'g', 'kg', 'gm', 'gram', 'grams', 'l', 'lt', 'ltr', 'liter', 'litre', 'ml', 'quintal'
]);

const COUNT_UNITS = new Set([
  'pcs', 'pc', 'piece', 'pieces', 'dozen', 'dozens', 'unit', 'units',
]);

const PACKAGE_UNITS = new Set([
  'packet', 'pkt', 'pkts', 'packets', 'bag', 'bags', 'box', 'boxes',
  'bottle', 'bottles', 'carton', 'cartons', 'case', 'cases', 'tin', 'tins',
  'jar', 'jars', 'pouch', 'pouches', 'sachet', 'sachets', 'can', 'cans',
  'pack', 'packs', 'crate', 'crates', 'sack', 'sacks', 'drum', 'drums',
  'roll', 'rolls', 'strip', 'strips', 'bundle', 'bundles', 'tray', 'trays',
]);

const PACKAGED_WEIGHT_SUFFIX_RE = /\b\d+(?:\.\d+)?\s*(?:kg|g|gm|gms|gram|grams|l|lt|ltr|ml)\b/i;

/**
 * Detect whether a product is likely sold as loose/bulk measure by weight/volume.
 */
export function detectIsLooseProduct(name: string, unit: string): boolean {
  const u = (unit || '').toLowerCase().trim();
  if (LOOSE_MEASURES.has(u)) return true;
  const n = (name || '').toLowerCase();
  if (/\bloose\b/.test(n)) return true;
  if (COUNT_UNITS.has(u)) return false;
  if (PACKAGE_UNITS.has(u) && PACKAGED_WEIGHT_SUFFIX_RE.test(n)) return false;
  return LOOSE_KEYWORDS.some((kw) => n.includes(kw));
}

const VOLUME_UNITS = new Set([
  'l', 'lt', 'ltr', 'ltrs', 'litre', 'litres', 'liter', 'liters',
  'ml', 'mls', 'millilitre', 'millilitres', 'milliliter', 'milliliters',
]);

const MASS_UNITS = new Set([
  'g', 'gm', 'gms', 'gr', 'gram', 'grams',
  'kg', 'kgs', 'kilo', 'kilos', 'kilogram', 'kilograms',
  'qtl', 'quintal', 'quintals', 'ton', 'tons', 'tonne', 'tonnes',
]);

/**
 * Resolve the standard reference selling unit (e.g. 'kg' or 'L').
 */
export function detectDefaultBasisUnit(unit: string, isLoose: boolean): string {
  const u = (unit || '').toLowerCase().trim();
  if (VOLUME_UNITS.has(u)) return 'L';
  if (MASS_UNITS.has(u)) return 'kg';
  return isLoose ? 'kg' : (unit || 'pcs');
}
