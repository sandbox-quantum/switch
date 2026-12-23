/**
 * The cloud regions the provider gateway may send a regional model provider's
 * calls to: each is a host of its own, so the gateway checks a login's region
 * against these lists before it fronts it.
 *
 * The hosted egress lists name the same hosts (`ai-providers` in
 * `deploy/hosted/controller/.../egress_lists.py`), and a test there reads this
 * file to hold the two equal. Adding a region is one line here and one host
 * there.
 */

/**
 * AWS commercial regions where Amazon Bedrock runs, each served at
 * `bedrock-runtime.<region>.amazonaws.com`. No GovCloud or China regions.
 */
export const BEDROCK_REGIONS: readonly string[] = [
  'us-east-1',
  'us-east-2',
  'us-west-1',
  'us-west-2',
  'ca-central-1',
  'ca-west-1',
  'mx-central-1',
  'sa-east-1',
  'eu-central-1',
  'eu-central-2',
  'eu-north-1',
  'eu-south-1',
  'eu-south-2',
  'eu-west-1',
  'eu-west-2',
  'eu-west-3',
  'il-central-1',
  'me-central-1',
  'me-south-1',
  'af-south-1',
  'ap-east-2',
  'ap-northeast-1',
  'ap-northeast-2',
  'ap-northeast-3',
  'ap-south-1',
  'ap-south-2',
  'ap-southeast-1',
  'ap-southeast-2',
  'ap-southeast-3',
  'ap-southeast-4',
  'ap-southeast-5',
  'ap-southeast-6',
  'ap-southeast-7',
];

/**
 * AWS commercial regions where Bedrock's Mantle API runs, each served at
 * `bedrock-mantle.<region>.api.aws`: a subset of `BEDROCK_REGIONS`. Which
 * models it serves differs by region (Claude isn't in every one).
 */
export const MANTLE_REGIONS: readonly string[] = [
  'us-east-1',
  'us-east-2',
  'us-west-2',
  'sa-east-1',
  'eu-central-1',
  'eu-north-1',
  'eu-south-1',
  'eu-west-1',
  'eu-west-2',
  'ap-northeast-1',
  'ap-south-1',
  'ap-southeast-2',
  'ap-southeast-3',
];

/**
 * Google Cloud regions where generative AI on Vertex AI runs, each served at
 * `<region>-aiplatform.googleapis.com`. The `global` location has a host of
 * its own (`aiplatform.googleapis.com`) and isn't listed here.
 */
export const VERTEX_REGIONS: readonly string[] = [
  'us-central1',
  'us-east1',
  'us-east4',
  'us-east5',
  'us-south1',
  'us-west1',
  'us-west4',
  'northamerica-northeast1',
  'southamerica-east1',
  'europe-central2',
  'europe-north1',
  'europe-southwest1',
  'europe-west1',
  'europe-west2',
  'europe-west3',
  'europe-west4',
  'europe-west6',
  'europe-west8',
  'europe-west9',
  'me-central1',
  'me-central2',
  'me-west1',
  'asia-east1',
  'asia-east2',
  'asia-northeast1',
  'asia-northeast3',
  'asia-south1',
  'asia-southeast1',
  'australia-southeast1',
];

/**
 * Vertex AI's multi-regions, each served at `aiplatform.<region>.rep.googleapis.com`,
 * where Claude Code calls them (`CLOUD_ML_REGION=us` or `eu`).
 */
export const VERTEX_MULTI_REGIONS: readonly string[] = ['us', 'eu'];

/** Vertex AI's location with no region: its own global host. */
export const VERTEX_GLOBAL = 'global';

/** Whether `region` is an AWS region where the gateway may call Bedrock. */
export function isBedrockRegion(region: string): boolean {
  return BEDROCK_REGIONS.includes(region);
}

/** Whether `region` is an AWS region where the gateway may call Bedrock's Mantle API. */
export function isMantleRegion(region: string): boolean {
  return MANTLE_REGIONS.includes(region);
}

/** Whether `region` is a Vertex AI location the gateway may call: a listed region or multi-region, or `global`. */
export function isVertexRegion(region: string): boolean {
  return (
    region === VERTEX_GLOBAL ||
    VERTEX_REGIONS.includes(region) ||
    VERTEX_MULTI_REGIONS.includes(region)
  );
}
