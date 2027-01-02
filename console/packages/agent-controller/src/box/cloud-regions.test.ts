import { describe, expect, it } from 'vitest';
import {
  BEDROCK_REGIONS,
  isBedrockRegion,
  isVertexRegion,
  VERTEX_MULTI_REGIONS,
  VERTEX_REGIONS,
} from './cloud-regions';
import { upstreamFor } from './provider-gateway';

describe('the cloud region lists', () => {
  it('name each region once, in the provider’s own form', () => {
    expect(new Set(BEDROCK_REGIONS).size).toBe(BEDROCK_REGIONS.length);
    expect(new Set(VERTEX_REGIONS).size).toBe(VERTEX_REGIONS.length);
    for (const region of BEDROCK_REGIONS) expect(region).toMatch(/^[a-z]{2}-[a-z]+-[0-9]$/);
    for (const region of VERTEX_REGIONS) expect(region).toMatch(/^[a-z]+-[a-z]+[0-9]+$/);
  });

  it('hold only commercial regions', () => {
    for (const region of ['us-gov-west-1', 'us-gov-east-1', 'cn-north-1', 'us-iso-east-1'])
      expect(isBedrockRegion(region), region).toBe(false);
    expect(isBedrockRegion('us-east-1')).toBe(true);
    expect(isBedrockRegion('eu-central-1')).toBe(true);
  });

  it('take Vertex’s global location and its us and eu multi-regions beside its regions, and nothing else', () => {
    expect(isVertexRegion('global')).toBe(true);
    expect(isVertexRegion('us')).toBe(true);
    expect(isVertexRegion('eu')).toBe(true);
    expect(isVertexRegion('us-east5')).toBe(true);
    expect(isVertexRegion('europe-west1')).toBe(true);
    for (const region of [
      '',
      'evil',
      'us-east-1',
      'europe-west1.attacker.example',
      'GLOBAL',
      'US',
      'asia',
      'us.rep',
      'eu.attacker.example',
    ])
      expect(isVertexRegion(region), region).toBe(false);
  });

  it('give each region its own host in the gateway', () => {
    for (const region of BEDROCK_REGIONS)
      expect(upstreamFor('bedrock', { region })).toBe(
        `https://bedrock-runtime.${region}.amazonaws.com`
      );
    for (const region of VERTEX_REGIONS)
      expect(upstreamFor('vertex', { project: 'p1', region })).toBe(
        `https://${region}-aiplatform.googleapis.com`
      );
    expect(upstreamFor('vertex', { project: 'p1', region: 'global' })).toBe(
      'https://aiplatform.googleapis.com'
    );
    expect(VERTEX_MULTI_REGIONS).toEqual(['us', 'eu']);
    for (const region of VERTEX_MULTI_REGIONS)
      expect(upstreamFor('vertex', { project: 'p1', region })).toBe(
        `https://aiplatform.${region}.rep.googleapis.com`
      );
  });
});
