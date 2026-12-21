import type {
  DocumentCreateInput,
  DocumentDetail,
  DocumentSummary,
  DocumentUpdateInput,
  PackageCreateInput,
  PackageDetail,
  PackageDocument,
  PackageMemberRemoveResult,
  PackageReference,
  PackageUpdateInput,
  ReferenceCreateInput,
  ReferenceDetail,
  ReferenceTypeCreateInput,
  ReferenceTypeDeleteResult,
  ReferenceTypeDetail,
  ReferenceTypeInfo,
  ReferenceTypeUpdateInput,
  ReferenceUpdateInput,
  ResourceDeleteResult,
  ResourceRoom,
} from '../contracts/resources';
import type { ChatsClientDeps, ChatsRequest } from './chats-client';

const at = (kind: 'references' | 'documents' | 'packages', id: string) =>
  `/${kind}/${encodeURIComponent(id)}`;
const typePath = (type: string) => `/references/reference-types/${encodeURIComponent(type)}`;

/**
 * The workspace's library: reference types, references, documents and
 * packages, the rooms each is attached to, and a package's members.
 * Attaching one to a room is `createRoomSettingsClient().setResourceAttached`.
 */
export class ResourcesClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(path: string, request: ChatsRequest = {}): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  /** The reference types the person can use: Switch's own and those they may read. */
  async referenceTypes(): Promise<ReferenceTypeInfo[]> {
    return this.json('/references/reference-types');
  }

  /** Every stored type the person may read, with what they may do to each. */
  async ownedReferenceTypes(): Promise<ReferenceTypeDetail[]> {
    return this.json('/references/reference-types/owned');
  }

  async createReferenceType(input: ReferenceTypeCreateInput): Promise<ReferenceTypeDetail> {
    return this.json('/references/reference-types', { method: 'POST', body: input });
  }

  async updateReferenceType(
    type: string,
    input: ReferenceTypeUpdateInput
  ): Promise<ReferenceTypeDetail> {
    return this.json(typePath(type), { method: 'PATCH', body: input });
  }

  async deleteReferenceType(type: string): Promise<ReferenceTypeDeleteResult> {
    return this.json(typePath(type), { method: 'DELETE' });
  }

  async references(): Promise<ReferenceDetail[]> {
    return this.json('/references');
  }

  async getReference(id: string): Promise<ReferenceDetail> {
    return this.json(at('references', id));
  }

  async createReference(input: ReferenceCreateInput): Promise<ReferenceDetail> {
    return this.json('/references', { method: 'POST', body: input });
  }

  async updateReference(id: string, input: ReferenceUpdateInput): Promise<ReferenceDetail> {
    return this.json(at('references', id), { method: 'PATCH', body: input });
  }

  async deleteReference(id: string): Promise<ResourceDeleteResult> {
    return this.json(at('references', id), { method: 'DELETE' });
  }

  async documents(): Promise<DocumentSummary[]> {
    return this.json('/documents');
  }

  async getDocument(id: string): Promise<DocumentDetail> {
    return this.json(at('documents', id));
  }

  async createDocument(input: DocumentCreateInput): Promise<DocumentDetail> {
    return this.json('/documents', { method: 'POST', body: input });
  }

  async updateDocument(id: string, input: DocumentUpdateInput): Promise<DocumentDetail> {
    return this.json(at('documents', id), { method: 'PATCH', body: input });
  }

  async deleteDocument(id: string): Promise<ResourceDeleteResult> {
    return this.json(at('documents', id), { method: 'DELETE' });
  }

  async packages(): Promise<PackageDetail[]> {
    return this.json('/packages');
  }

  async getPackage(id: string): Promise<PackageDetail> {
    return this.json(at('packages', id));
  }

  async createPackage(input: PackageCreateInput): Promise<PackageDetail> {
    return this.json('/packages', { method: 'POST', body: input });
  }

  async updatePackage(id: string, input: PackageUpdateInput): Promise<PackageDetail> {
    return this.json(at('packages', id), { method: 'PATCH', body: input });
  }

  async deletePackage(id: string): Promise<ResourceDeleteResult> {
    return this.json(at('packages', id), { method: 'DELETE' });
  }

  /** The rooms a reference, document or package is attached to that the person may read. */
  async rooms(kind: 'references' | 'documents' | 'packages', id: string): Promise<ResourceRoom[]> {
    return this.json(`${at(kind, id)}/rooms`);
  }

  async packageReferences(id: string): Promise<PackageReference[]> {
    return this.json(`${at('packages', id)}/references`);
  }

  async packageDocuments(id: string): Promise<PackageDocument[]> {
    return this.json(`${at('packages', id)}/documents`);
  }

  async addReferenceToPackage(packageId: string, referenceId: string): Promise<void> {
    await this.deps.call(
      `${at('packages', packageId)}/references/${encodeURIComponent(referenceId)}`,
      {
        method: 'POST',
      }
    );
  }

  async removeReferenceFromPackage(
    packageId: string,
    referenceId: string
  ): Promise<PackageMemberRemoveResult> {
    return this.json(`${at('packages', packageId)}/references/${encodeURIComponent(referenceId)}`, {
      method: 'DELETE',
    });
  }

  async addDocumentToPackage(packageId: string, documentId: string): Promise<void> {
    await this.deps.call(
      `${at('packages', packageId)}/documents/${encodeURIComponent(documentId)}`,
      {
        method: 'POST',
      }
    );
  }

  async removeDocumentFromPackage(
    packageId: string,
    documentId: string
  ): Promise<PackageMemberRemoveResult> {
    return this.json(`${at('packages', packageId)}/documents/${encodeURIComponent(documentId)}`, {
      method: 'DELETE',
    });
  }
}
