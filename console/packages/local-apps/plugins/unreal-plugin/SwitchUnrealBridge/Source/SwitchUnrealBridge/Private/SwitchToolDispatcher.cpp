#include "SwitchToolDispatcher.h"

#include "AssetRegistry/AssetRegistryModule.h"
#if WITH_SWITCH_FAB_TOOLSET
#include "AsyncFunctionResult/AsyncFunctionResultString.h"
#endif
#include "ContentBrowserModule.h"
#include "Components/SceneCaptureComponent2D.h"
#include "Editor.h"
#include "EditorViewportClient.h"
#include "Engine/Blueprint.h"
#include "Engine/SceneCapture2D.h"
#include "Engine/StaticMesh.h"
#include "Engine/TextureRenderTarget2D.h"
#include "Engine/Selection.h"
#include "Engine/StaticMeshActor.h"
#include "EngineUtils.h"
#include "HAL/PlatformProcess.h"
#include "IContentBrowserSingleton.h"
#include "IImageWrapper.h"
#include "IImageWrapperModule.h"
#include "IPythonScriptPlugin.h"
#include "ImageUtils.h"
#include "LevelEditor.h"
#include "LevelEditorViewport.h"
#include "Misc/EngineVersion.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"
#include "ScopedTransaction.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "ShaderCompiler.h"
#include "ShowFlags.h"
#include "TextureResource.h"
#include "UObject/UnrealType.h"
#include "UnrealClient.h"

#define LOCTEXT_NAMESPACE "SwitchUnrealBridge"

DEFINE_LOG_CATEGORY_STATIC(LogSwitchToolDispatcher, Log, All);

namespace
{
TArray<TSharedPtr<FJsonValue>> VecToJson(const FVector& V)
{
    return {
        MakeShared<FJsonValueNumber>(V.X),
        MakeShared<FJsonValueNumber>(V.Y),
        MakeShared<FJsonValueNumber>(V.Z),
    };
}

TArray<TSharedPtr<FJsonValue>> RotToJson(const FRotator& R)
{
    return {
        MakeShared<FJsonValueNumber>(R.Pitch),
        MakeShared<FJsonValueNumber>(R.Yaw),
        MakeShared<FJsonValueNumber>(R.Roll),
    };
}

bool JsonToVec(const TSharedRef<FJsonObject>& Obj, const FString& Field, FVector& OutVec)
{
    const TArray<TSharedPtr<FJsonValue>>* Arr = nullptr;
    if (!Obj->TryGetArrayField(Field, Arr) || !Arr || Arr->Num() != 3)
    {
        return false;
    }
    OutVec = FVector((*Arr)[0]->AsNumber(), (*Arr)[1]->AsNumber(), (*Arr)[2]->AsNumber());
    return true;
}

FString WithObjectName(const FString& PackagePath)
{
    int32 SlashIndex = INDEX_NONE;
    PackagePath.FindLastChar(TEXT('/'), SlashIndex);
    const FString ObjectName = SlashIndex >= 0 ? PackagePath.RightChop(SlashIndex + 1) : PackagePath;
    return ObjectName.Contains(TEXT(".")) ? PackagePath : PackagePath + TEXT(".") + ObjectName;
}

UStaticMesh* LoadStaticMeshByPath(const FString& MeshPath)
{
    if (MeshPath.IsEmpty())
    {
        return nullptr;
    }
    if (UStaticMesh* Mesh = LoadObject<UStaticMesh>(nullptr, *MeshPath))
    {
        return Mesh;
    }
    return LoadObject<UStaticMesh>(nullptr, *WithObjectName(MeshPath));
}

UClass* LoadActorClassByName(const FString& ClassPath)
{
    if (UClass* Class = LoadClass<AActor>(nullptr, *ClassPath))
    {
        return Class;
    }
    if (!ClassPath.Contains(TEXT("/")) && !ClassPath.Contains(TEXT(".")))
    {
        return LoadClass<AActor>(nullptr, *(TEXT("/Script/Engine.") + ClassPath));
    }
    return nullptr;
}

bool JsonValueToPropertyText(const TSharedPtr<FJsonValue>& Value, FString& OutText)
{
    if (!Value)
    {
        return false;
    }
    if (Value->Type == EJson::String)
    {
        OutText = Value->AsString();
        return true;
    }
    if (Value->Type == EJson::Number)
    {
        OutText = FString::SanitizeFloat(Value->AsNumber());
        return true;
    }
    if (Value->Type == EJson::Boolean)
    {
        OutText = Value->AsBool() ? TEXT("True") : TEXT("False");
        return true;
    }
    return false;
}

bool SetNamedProperty(
    UObject* Owner,
    const FString& PropertyName,
    const TSharedPtr<FJsonValue>& Value,
    FString& OutError)
{
    FProperty* Property = Owner->GetClass()->FindPropertyByName(FName(*PropertyName));
    if (!Property)
    {
        OutError = FString::Printf(
            TEXT("Property '%s' not found on %s."),
            *PropertyName,
            *Owner->GetClass()->GetName());
        return false;
    }

    FString Text;
    if (!JsonValueToPropertyText(Value, Text))
    {
        OutError = FString::Printf(
            TEXT("Property '%s' needs a string, number, or boolean value on %s."),
            *PropertyName,
            *Owner->GetClass()->GetName());
        return false;
    }

    if (FObjectProperty* ObjectProperty = CastField<FObjectProperty>(Property))
    {
        if (Value->Type == EJson::String)
        {
            const FString FullPath = WithObjectName(Text);
            if (UObject* Loaded = LoadObject<UObject>(nullptr, *FullPath))
            {
                Owner->PreEditChange(Property);
                Owner->Modify();
                ObjectProperty->SetObjectPropertyValue_InContainer(Owner, Loaded);
                FPropertyChangedEvent ChangedEvent(Property);
                Owner->PostEditChangeProperty(ChangedEvent);
                if (UActorComponent* Comp = Cast<UActorComponent>(Owner))
                {
                    Comp->MarkRenderStateDirty();
                }
                return true;
            }
        }
        (void)ObjectProperty;
    }

    if (const FNumericProperty* NumericProperty = CastField<FNumericProperty>(Property))
    {
        if (NumericProperty->IsInteger() && Value->Type == EJson::Number)
        {
            const double RawNumber = Value->AsNumber();
            const double Rounded = FMath::RoundToDouble(RawNumber);
            if (!FMath::IsFinite(RawNumber) || FMath::Abs(RawNumber - Rounded) > 1e-9)
            {
                OutError = FString::Printf(
                    TEXT("Property '%s' on %s requires an integer value."),
                    *PropertyName,
                    *Owner->GetClass()->GetName());
                return false;
            }
            Text = FString::Printf(TEXT("%lld"), static_cast<long long>(Rounded));
        }
    }

    Owner->PreEditChange(Property);
    Owner->Modify();
    const TCHAR* Remaining = Property->ImportText_InContainer(*Text, Owner, Owner, PPF_None);
    if (!Remaining || *Remaining != TEXT('\0'))
    {
        OutError = FString::Printf(
            TEXT("Value '%s' does not import into property '%s' on %s."),
            *Text,
            *PropertyName,
            *Owner->GetClass()->GetName());
        return false;
    }
    FPropertyChangedEvent ChangedEvent(Property);
    Owner->PostEditChangeProperty(ChangedEvent);
    if (UActorComponent* Comp = Cast<UActorComponent>(Owner))
    {
        Comp->MarkRenderStateDirty();
    }
    return true;
}

bool SetActorPropertyByName(
    AActor* Actor,
    const FString& PropertyName,
    const TSharedPtr<FJsonValue>& Value,
    FString& OutError)
{
    if (Actor->GetClass()->FindPropertyByName(FName(*PropertyName)))
    {
        return SetNamedProperty(Actor, PropertyName, Value, OutError);
    }
    for (UActorComponent* Component : Actor->GetComponents())
    {
        if (Component && Component->GetClass()->FindPropertyByName(FName(*PropertyName)))
        {
            return SetNamedProperty(Component, PropertyName, Value, OutError);
        }
    }
    OutError = FString::Printf(
        TEXT("Property '%s' not found on actor '%s' or its components."),
        *PropertyName,
        *Actor->GetActorLabel());
    return false;
}

UWorld* GetEditorWorld()
{
    return GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
}
} // namespace

FSwitchLogCapture::FSwitchLogCapture()
{
    if (GLog)
    {
        GLog->AddOutputDevice(this);
    }
}

FSwitchLogCapture::~FSwitchLogCapture()
{
    if (GLog)
    {
        GLog->RemoveOutputDevice(this);
    }
}

void FSwitchLogCapture::Serialize(const TCHAR* V, ELogVerbosity::Type Verbosity, const FName& Category)
{
    FScopeLock Lock(&Mutex);
    if (Buffer.Num() >= MaxBufferedLines)
    {
        Buffer.RemoveAt(0, Buffer.Num() - MaxBufferedLines + 1, EAllowShrinking::No);
    }
    Buffer.Add({ Category.ToString(), Verbosity, FString(V) });
}

TArray<FSwitchLogCapture::FEntry> FSwitchLogCapture::Tail(
    int32 MaxLines,
    const FString& CategoryFilter,
    const FString& MinSeverity) const
{
    FScopeLock Lock(&Mutex);
    TArray<FEntry> Filtered;
    for (const FEntry& Entry : Buffer)
    {
        if (!CategoryFilter.IsEmpty() && !Entry.Category.Equals(CategoryFilter, ESearchCase::IgnoreCase))
        {
            continue;
        }
        if (MinSeverity == TEXT("error") && Entry.Verbosity > ELogVerbosity::Error)
        {
            continue;
        }
        if (MinSeverity == TEXT("warning") && Entry.Verbosity > ELogVerbosity::Warning)
        {
            continue;
        }
        Filtered.Add(Entry);
    }

    const int32 ClampedMaxLines = FMath::Max(MaxLines, 1);
    if (Filtered.Num() > ClampedMaxLines)
    {
        Filtered.RemoveAt(0, Filtered.Num() - ClampedMaxLines);
    }
    return Filtered;
}

FSwitchToolDispatcher::FSwitchToolDispatcher()
    : LogCapture(MakeUnique<FSwitchLogCapture>())
{
}

FSwitchToolDispatcher::~FSwitchToolDispatcher() = default;

TSharedRef<FJsonObject> FSwitchToolDispatcher::MakeOk(
    const TSharedRef<FJsonObject>& Data,
    const FString& UndoLabel)
{
    TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
    Out->SetBoolField(TEXT("ok"), true);
    Out->SetObjectField(TEXT("data"), Data);
    if (!UndoLabel.IsEmpty())
    {
        Out->SetStringField(TEXT("undoLabel"), UndoLabel);
    }
    return Out;
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::MakeError(const FString& Code, const FString& Message)
{
    TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
    Out->SetBoolField(TEXT("ok"), false);
    Out->SetStringField(TEXT("errorCode"), Code);
    Out->SetStringField(TEXT("errorMessage"), Message);
    return Out;
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::Dispatch(const TSharedRef<FJsonObject>& CallParams)
{
    FString ToolName;
    if (!CallParams->TryGetStringField(TEXT("name"), ToolName))
    {
        return MakeError(TEXT("INVALID_PARAMS"), TEXT("Missing tool name."));
    }

    TSharedPtr<FJsonObject> ArgsObj;
    const TSharedPtr<FJsonObject>* ArgsPtr = nullptr;
    if (CallParams->TryGetObjectField(TEXT("args"), ArgsPtr) && ArgsPtr && ArgsPtr->IsValid())
    {
        ArgsObj = *ArgsPtr;
    }
    else
    {
        ArgsObj = MakeShared<FJsonObject>();
    }
    TSharedRef<FJsonObject> Args = ArgsObj.ToSharedRef();

    FString UndoLabel;
    CallParams->TryGetStringField(TEXT("undoLabel"), UndoLabel);

    FString ArtifactDir;
    CallParams->TryGetStringField(TEXT("artifactDir"), ArtifactDir);

    FString WorkingDir;
    CallParams->TryGetStringField(TEXT("workingDir"), WorkingDir);

    if (ToolName == TEXT("unreal_get_state"))
    {
        return HandleGetState();
    }
    if (ToolName == TEXT("unreal_get_selection"))
    {
        return HandleGetSelection();
    }
    if (ToolName == TEXT("unreal_search_assets"))
    {
        return HandleSearchAssets(Args);
    }
    if (ToolName == TEXT("unreal_get_level_actors"))
    {
        return HandleGetLevelActors(Args);
    }
    if (ToolName == TEXT("unreal_read_logs"))
    {
        return HandleReadLogs(Args);
    }
    if (ToolName == TEXT("unreal_capture_viewport"))
    {
        return HandleCaptureViewport(Args, ArtifactDir);
    }
    if (ToolName == TEXT("unreal_manage_actors"))
    {
        return HandleManageActors(Args, UndoLabel);
    }
    if (ToolName == TEXT("unreal_blueprint_inspect"))
    {
        return HandleBlueprintInspect(Args);
    }
    if (ToolName == TEXT("unreal_control_pie"))
    {
        return HandleControlPie(Args);
    }
    if (ToolName == TEXT("unreal_exec_python"))
    {
        FString Code;
        if (!Args->TryGetStringField(TEXT("code"), Code))
        {
            return MakeError(TEXT("INVALID_PARAMS"), TEXT("unreal_exec_python requires `code`."));
        }
        FString CustomLabel;
        if (Args->TryGetStringField(TEXT("undoLabel"), CustomLabel) && !CustomLabel.IsEmpty())
        {
            UndoLabel = CustomLabel;
        }
        return HandleExecPython(Code, UndoLabel);
    }

    if (ToolName == TEXT("unreal_import_asset") ||
        ToolName == TEXT("unreal_manage_materials") ||
        ToolName == TEXT("unreal_manage_data_assets") ||
        ToolName == TEXT("unreal_run_build_or_compile"))
    {
        return HandleViaPythonHelper(ToolName, Args, UndoLabel, WorkingDir);
    }

    return MakeError(TEXT("INVALID_PARAMS"), FString::Printf(TEXT("Unknown Unreal tool: %s"), *ToolName));
}

UAsyncFunctionResultString* FSwitchToolDispatcher::TryStartFabCall(
    const TSharedRef<FJsonObject>& CallParams,
    TSharedPtr<FJsonObject>& OutImmediate)
{
    OutImmediate = nullptr;

    FString ToolName;
    if (!CallParams->TryGetStringField(TEXT("name"), ToolName))
    {
        return nullptr;
    }

    FString FunctionName;
    if (ToolName == TEXT("unreal_search_fab_listings"))
    {
        FunctionName = TEXT("SearchFabListings");
    }
    else if (ToolName == TEXT("unreal_search_fab_sellers"))
    {
        FunctionName = TEXT("SearchFabSellers");
    }
    else if (ToolName == TEXT("unreal_get_fab_listing_details"))
    {
        FunctionName = TEXT("GetFabListingDetails");
    }
    else if (ToolName == TEXT("unreal_search_fab_my_library"))
    {
        FunctionName = TEXT("SearchFabMyLibrary");
    }
    else if (ToolName == TEXT("unreal_install_fab_listing"))
    {
        FunctionName = TEXT("InstallFabListing");
    }
    else if (ToolName == TEXT("unreal_fab_sign_in"))
    {
        FunctionName = TEXT("FabSignIn");
    }
    else
    {
        return nullptr;
    }

#if !WITH_SWITCH_FAB_TOOLSET
    OutImmediate = MakeError(
        TEXT("FAB_UNAVAILABLE"),
        TEXT("Fab tools require Unreal Engine 5.9 or newer."));
    return nullptr;
#else
    TSharedPtr<FJsonObject> ArgsObj;
    const TSharedPtr<FJsonObject>* ArgsPtr = nullptr;
    if (CallParams->TryGetObjectField(TEXT("args"), ArgsPtr) && ArgsPtr && ArgsPtr->IsValid())
    {
        ArgsObj = *ArgsPtr;
    }
    else
    {
        ArgsObj = MakeShared<FJsonObject>();
    }
    TSharedRef<FJsonObject> Args = ArgsObj.ToSharedRef();

    auto GetStr = [&Args](const TCHAR* Field) {
        FString Value;
        Args->TryGetStringField(Field, Value);
        return Value;
    };
    auto GetInt = [&Args](const TCHAR* Field, int32 Default) {
        double Value = 0.0;
        return Args->TryGetNumberField(Field, Value) ? static_cast<int32>(Value) : Default;
    };
    bool bFreeOnly = false;
    Args->TryGetBoolField(TEXT("freeOnly"), bFreeOnly);

    // UFabToolset's header is private to its module, so resolve the class and
    // call its static functions through reflection, as the ToolsetRegistry
    // does for AICallable functions.
    UClass* FabClass = FindObject<UClass>(nullptr, TEXT("/Script/FabToolset.FabToolset"));
    if (!FabClass)
    {
        FModuleManager::Get().LoadModule(TEXT("FabToolset"));
        FabClass = FindObject<UClass>(nullptr, TEXT("/Script/FabToolset.FabToolset"));
    }
    if (!FabClass)
    {
        OutImmediate = MakeError(
            TEXT("FAB_UNAVAILABLE"),
            TEXT("This editor has no Fab toolset: the Fab plugin is not enabled in this project. "
                 "Enable the Fab plugin, restart the editor, and try again."));
        return nullptr;
    }

    UFunction* Fn = FabClass->FindFunctionByName(FName(*FunctionName));
    if (!Fn)
    {
        OutImmediate = MakeError(
            TEXT("FAB_UNAVAILABLE"),
            FString::Printf(TEXT("This engine's Fab toolset has no %s."), *FunctionName));
        return nullptr;
    }

    uint8* ParamsMemory = (uint8*)FMemory::Malloc(Fn->GetStructureSize());
    Fn->InitializeStruct(ParamsMemory);

    auto SetStr = [Fn, ParamsMemory, &FunctionName](const TCHAR* Name, const FString& Value) {
        if (FStrProperty* Prop = FindFProperty<FStrProperty>(Fn, Name))
        {
            Prop->SetPropertyValue(Prop->ContainerPtrToValuePtr<FString>(ParamsMemory), Value);
        }
        else
        {
            UE_LOG(LogSwitchToolDispatcher, Warning, TEXT("UFabToolset::%s missing string parameter %s"), *FunctionName, Name);
        }
    };
    auto SetBool = [Fn, ParamsMemory, &FunctionName](const TCHAR* Name, bool Value) {
        if (FBoolProperty* Prop = FindFProperty<FBoolProperty>(Fn, Name))
        {
            Prop->SetPropertyValue_InContainer(ParamsMemory, Value);
        }
        else
        {
            UE_LOG(LogSwitchToolDispatcher, Warning, TEXT("UFabToolset::%s missing bool parameter %s"), *FunctionName, Name);
        }
    };
    auto SetInt = [Fn, ParamsMemory, &FunctionName](const TCHAR* Name, int32 Value) {
        if (FIntProperty* Prop = FindFProperty<FIntProperty>(Fn, Name))
        {
            Prop->SetPropertyValue(Prop->ContainerPtrToValuePtr<int32>(ParamsMemory), Value);
        }
        else
        {
            UE_LOG(LogSwitchToolDispatcher, Warning, TEXT("UFabToolset::%s missing int parameter %s"), *FunctionName, Name);
        }
    };

    if (FunctionName == TEXT("SearchFabListings"))
    {
        SetStr(TEXT("Keywords"), GetStr(TEXT("keywords")));
        SetStr(TEXT("SortBy"), GetStr(TEXT("sortBy")));
        SetBool(TEXT("bFreeOnly"), bFreeOnly);
        SetStr(TEXT("AssetFormats"), GetStr(TEXT("assetFormats")));
        SetInt(TEXT("Count"), GetInt(TEXT("count"), 12));
        SetStr(TEXT("Cursor"), GetStr(TEXT("cursor")));
        SetStr(TEXT("ListingTypes"), GetStr(TEXT("listingTypes")));
        SetStr(TEXT("Categories"), GetStr(TEXT("categories")));
        SetStr(TEXT("Sellers"), GetStr(TEXT("sellers")));
        SetStr(TEXT("ExcludedSellers"), GetStr(TEXT("excludedSellers")));
        SetStr(TEXT("Licenses"), GetStr(TEXT("licenses")));
        SetInt(TEXT("MinAverageRating"), GetInt(TEXT("minAverageRating"), 0));
        SetStr(TEXT("Tags"), GetStr(TEXT("tags")));
    }
    else if (FunctionName == TEXT("SearchFabSellers"))
    {
        SetStr(TEXT("SellerName"), GetStr(TEXT("sellerName")));
        SetInt(TEXT("Count"), GetInt(TEXT("count"), 12));
        SetStr(TEXT("Cursor"), GetStr(TEXT("cursor")));
    }
    else if (FunctionName == TEXT("GetFabListingDetails"))
    {
        SetStr(TEXT("ListingId"), GetStr(TEXT("listingId")));
    }
    else if (FunctionName == TEXT("SearchFabMyLibrary"))
    {
        SetStr(TEXT("Keywords"), GetStr(TEXT("keywords")));
        SetStr(TEXT("AssetFormats"), GetStr(TEXT("assetFormats")));
        SetStr(TEXT("SortBy"), GetStr(TEXT("sortBy")));
        SetInt(TEXT("Count"), GetInt(TEXT("count"), 12));
        SetStr(TEXT("Cursor"), GetStr(TEXT("cursor")));
        SetStr(TEXT("ListingTypes"), GetStr(TEXT("listingTypes")));
        SetStr(TEXT("Categories"), GetStr(TEXT("categories")));
        SetStr(TEXT("Sellers"), GetStr(TEXT("sellers")));
        SetStr(TEXT("ExcludedSellers"), GetStr(TEXT("excludedSellers")));
        SetStr(TEXT("Licenses"), GetStr(TEXT("licenses")));
        SetStr(TEXT("Tags"), GetStr(TEXT("tags")));
        SetStr(TEXT("AddedSince"), GetStr(TEXT("addedSince")));
        SetInt(TEXT("MinAverageRating"), GetInt(TEXT("minAverageRating"), 0));
    }
    else if (FunctionName == TEXT("InstallFabListing"))
    {
        SetStr(TEXT("ListingId"), GetStr(TEXT("listingId")));
        SetStr(TEXT("AssetFormat"), GetStr(TEXT("assetFormat")));
        SetStr(TEXT("EngineVersion"), GetStr(TEXT("engineVersion")));
        SetStr(TEXT("DistributionMethod"), GetStr(TEXT("distributionMethod")));
        SetStr(TEXT("Title"), GetStr(TEXT("title")));
    }

    FabClass->GetDefaultObject()->ProcessEvent(Fn, ParamsMemory);

    FObjectProperty* ReturnProp = FindFProperty<FObjectProperty>(Fn, TEXT("ReturnValue"));
    UAsyncFunctionResultString* Result = ReturnProp
        ? Cast<UAsyncFunctionResultString>(
              ReturnProp->GetObjectPropertyValue(
                  ReturnProp->ContainerPtrToValuePtr<void>(ParamsMemory)))
        : nullptr;

    Fn->DestroyStruct(ParamsMemory);
    FMemory::Free(ParamsMemory);

    if (!Result)
    {
        OutImmediate = MakeError(TEXT("FAB_ERROR"), TEXT("The Fab toolset returned no result."));
        return nullptr;
    }
    return Result;
#endif
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleGetState()
{
    UWorld* World = GetEditorWorld();
    FAssetRegistryModule& AssetRegistry = FModuleManager::LoadModuleChecked<FAssetRegistryModule>(TEXT("AssetRegistry"));

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetStringField(TEXT("uprojectPath"), FPaths::ConvertRelativePathToFull(FPaths::GetProjectFilePath()));
    Data->SetStringField(TEXT("engineVersion"), FEngineVersion::Current().ToString(EVersionComponent::Patch));
    Data->SetStringField(TEXT("currentLevel"), World ? World->GetMapName() : TEXT(""));
    Data->SetBoolField(TEXT("isPieActive"), GEditor && GEditor->PlayWorld != nullptr);
    Data->SetBoolField(TEXT("isAssetRegistryLoading"), AssetRegistry.Get().IsLoadingAssets());
    Data->SetNumberField(TEXT("compilingShaders"),
        GShaderCompilingManager ? GShaderCompilingManager->GetNumRemainingJobs() : 0);
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleGetSelection()
{
    TArray<TSharedPtr<FJsonValue>> Actors;
    if (GEditor && GEditor->GetSelectedActors())
    {
        for (FSelectionIterator It(*GEditor->GetSelectedActors()); It; ++It)
        {
            if (AActor* Actor = Cast<AActor>(*It))
            {
                TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
                Item->SetStringField(TEXT("label"), Actor->GetActorLabel());
                Item->SetStringField(TEXT("name"), Actor->GetName());
                Item->SetStringField(TEXT("class"), Actor->GetClass()->GetName());
                Actors.Add(MakeShared<FJsonValueObject>(Item));
            }
        }
    }

    TArray<TSharedPtr<FJsonValue>> Assets;
    FContentBrowserModule& ContentBrowser = FModuleManager::LoadModuleChecked<FContentBrowserModule>(TEXT("ContentBrowser"));
    TArray<FAssetData> SelectedAssets;
    ContentBrowser.Get().GetSelectedAssets(SelectedAssets);
    for (const FAssetData& Asset : SelectedAssets)
    {
        TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
        Item->SetStringField(TEXT("name"), Asset.AssetName.ToString());
        Item->SetStringField(TEXT("objectPath"), Asset.GetObjectPathString());
        Item->SetStringField(TEXT("class"), Asset.AssetClassPath.GetAssetName().ToString());
        Assets.Add(MakeShared<FJsonValueObject>(Item));
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetArrayField(TEXT("selectedActors"), Actors);
    Data->SetArrayField(TEXT("selectedAssets"), Assets);
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleSearchAssets(const TSharedRef<FJsonObject>& Args)
{
    FString Path = TEXT("/Game");
    Args->TryGetStringField(TEXT("path"), Path);
    FString ClassName;
    Args->TryGetStringField(TEXT("className"), ClassName);
    FString Query;
    Args->TryGetStringField(TEXT("query"), Query);
    int32 MaxResults = 100;
    Args->TryGetNumberField(TEXT("maxResults"), MaxResults);

    FAssetRegistryModule& AssetRegistry = FModuleManager::LoadModuleChecked<FAssetRegistryModule>(TEXT("AssetRegistry"));
    FARFilter Filter;
    Filter.PackagePaths.Add(*Path);
    Filter.bRecursivePaths = true;

    TArray<FAssetData> Found;
    AssetRegistry.Get().GetAssets(Filter, Found);

    TArray<TSharedPtr<FJsonValue>> Items;
    for (const FAssetData& Asset : Found)
    {
        const FString AssetClass = Asset.AssetClassPath.GetAssetName().ToString();
        if (!ClassName.IsEmpty() && !AssetClass.Equals(ClassName, ESearchCase::IgnoreCase))
        {
            continue;
        }
        const FString Name = Asset.AssetName.ToString();
        if (!Query.IsEmpty() && !Name.Contains(Query, ESearchCase::IgnoreCase))
        {
            continue;
        }
        TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
        Item->SetStringField(TEXT("name"), Name);
        Item->SetStringField(TEXT("objectPath"), Asset.GetObjectPathString());
        Item->SetStringField(TEXT("packagePath"), Asset.PackagePath.ToString());
        Item->SetStringField(TEXT("class"), AssetClass);
        Items.Add(MakeShared<FJsonValueObject>(Item));
        if (Items.Num() >= MaxResults)
        {
            break;
        }
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetArrayField(TEXT("assets"), Items);
    Data->SetNumberField(TEXT("count"), Items.Num());
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleGetLevelActors(const TSharedRef<FJsonObject>& Args)
{
    UWorld* World = GetEditorWorld();
    if (!World)
    {
        return MakeError(TEXT("NO_ACTIVE_INSTANCE"), TEXT("No active editor world."));
    }

    FString ClassName;
    Args->TryGetStringField(TEXT("className"), ClassName);
    FString Tag;
    Args->TryGetStringField(TEXT("tag"), Tag);
    FString FolderPath;
    Args->TryGetStringField(TEXT("folderPath"), FolderPath);
    int32 MaxActors = 200;
    Args->TryGetNumberField(TEXT("maxActors"), MaxActors);

    TArray<TSharedPtr<FJsonValue>> Items;
    for (TActorIterator<AActor> It(World); It; ++It)
    {
        AActor* Actor = *It;
        if (!IsValid(Actor))
        {
            continue;
        }
        if (!ClassName.IsEmpty() && !Actor->GetClass()->GetName().Equals(ClassName, ESearchCase::IgnoreCase))
        {
            continue;
        }
        if (!Tag.IsEmpty() && !Actor->ActorHasTag(*Tag))
        {
            continue;
        }
        if (!FolderPath.IsEmpty() && !Actor->GetFolderPath().ToString().StartsWith(FolderPath))
        {
            continue;
        }

        TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
        Item->SetStringField(TEXT("label"), Actor->GetActorLabel());
        Item->SetStringField(TEXT("name"), Actor->GetName());
        Item->SetStringField(TEXT("class"), Actor->GetClass()->GetName());
        Item->SetArrayField(TEXT("location"), VecToJson(Actor->GetActorLocation()));
        Item->SetArrayField(TEXT("rotation"), RotToJson(Actor->GetActorRotation()));
        Item->SetArrayField(TEXT("scale"), VecToJson(Actor->GetActorScale3D()));
        Items.Add(MakeShared<FJsonValueObject>(Item));

        if (Items.Num() >= MaxActors)
        {
            break;
        }
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetStringField(TEXT("level"), World->GetMapName());
    Data->SetArrayField(TEXT("actors"), Items);
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleReadLogs(const TSharedRef<FJsonObject>& Args)
{
    int32 MaxLines = 100;
    Args->TryGetNumberField(TEXT("maxLines"), MaxLines);
    MaxLines = FMath::Clamp(MaxLines, 1, 500);
    FString Category;
    Args->TryGetStringField(TEXT("category"), Category);
    FString MinSeverity = TEXT("all");
    Args->TryGetStringField(TEXT("minSeverity"), MinSeverity);

    TArray<FSwitchLogCapture::FEntry> Entries = LogCapture->Tail(MaxLines, Category, MinSeverity);
    TArray<TSharedPtr<FJsonValue>> Lines;
    for (const auto& Entry : Entries)
    {
        TSharedRef<FJsonObject> Line = MakeShared<FJsonObject>();
        Line->SetStringField(TEXT("category"), Entry.Category);
        Line->SetStringField(TEXT("verbosity"), ToString(Entry.Verbosity));
        Line->SetStringField(TEXT("message"), Entry.Message);
        Lines.Add(MakeShared<FJsonValueObject>(Line));
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetArrayField(TEXT("lines"), Lines);
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleCaptureViewport(
    const TSharedRef<FJsonObject>& Args,
    const FString& ArtifactDir)
{
    UWorld* World = GetEditorWorld();
    if (!World)
    {
        return MakeError(TEXT("NO_ACTIVE_INSTANCE"), TEXT("No active editor world."));
    }
    if (GEditor && GEditor->PlayWorld != nullptr)
    {
        return MakeError(
            TEXT("EDITOR_BUSY"),
            TEXT("Cannot capture the editor viewport while Play-in-Editor (PIE) is active. Stop PIE first."));
    }

    int32 Width = 1280;
    int32 Height = 720;
    Args->TryGetNumberField(TEXT("width"), Width);
    Args->TryGetNumberField(TEXT("height"), Height);
    Width = FMath::Clamp(Width, 128, 2048);
    Height = FMath::Clamp(Height, 128, 2048);

    FString ViewModeStr;
    Args->TryGetStringField(TEXT("viewMode"), ViewModeStr);
    EViewModeIndex ViewMode = VMI_Lit;
    bool bHasViewMode = !ViewModeStr.IsEmpty() && !ViewModeStr.Equals(TEXT("lit"), ESearchCase::IgnoreCase);
    if (ViewModeStr.Equals(TEXT("unlit"), ESearchCase::IgnoreCase))
    {
        ViewMode = VMI_Unlit;
    }
    else if (ViewModeStr.Equals(TEXT("wireframe"), ESearchCase::IgnoreCase))
    {
        ViewMode = VMI_Wireframe;
    }
    else if (ViewModeStr.Equals(TEXT("collision"), ESearchCase::IgnoreCase))
    {
        ViewMode = VMI_CollisionVisibility;
    }
    else if (ViewModeStr.Equals(TEXT("lightmap_density"), ESearchCase::IgnoreCase))
    {
        ViewMode = VMI_LightmapDensity;
    }
    else
    {
        bHasViewMode = false;
    }

    FViewport* Viewport = GEditor ? GEditor->GetActiveViewport() : nullptr;
    FEditorViewportClient* ViewportClient = nullptr;
    if (GEditor && Viewport)
    {
        for (FLevelEditorViewportClient* LevelClient : GEditor->GetLevelViewportClients())
        {
            if (LevelClient && LevelClient->Viewport == Viewport)
            {
                ViewportClient = LevelClient;
                break;
            }
        }
    }
    if (!ViewportClient && GCurrentLevelEditingViewportClient)
    {
        ViewportClient = GCurrentLevelEditingViewportClient;
    }

    TSet<FString> TargetSet;
    const TArray<TSharedPtr<FJsonValue>>* TargetsArr = nullptr;
    if (Args->TryGetArrayField(TEXT("targetActors"), TargetsArr) && TargetsArr)
    {
        for (const auto& Val : *TargetsArr)
        {
            TargetSet.Add(Val->AsString());
        }
    }

    FVector CameraLocation = FVector::ZeroVector;
    FRotator CameraRotation = FRotator::ZeroRotator;
    TArray<FString> FramedLabels;
    if (ViewportClient)
    {
        CameraLocation = ViewportClient->GetViewLocation();
        CameraRotation = ViewportClient->GetViewRotation();
    }

    EViewModeIndex PreviousViewMode = VMI_Lit;
    bool bChangedViewMode = false;

    if (TargetSet.Num() > 0)
    {
        FBox Bounds(ForceInit);
        for (TActorIterator<AActor> It(World); It; ++It)
        {
            AActor* Actor = *It;
            if (!IsValid(Actor) ||
                !(TargetSet.Contains(Actor->GetActorLabel()) || TargetSet.Contains(Actor->GetName())))
            {
                continue;
            }
            FVector Origin;
            FVector Extent;
            Actor->GetActorBounds(false, Origin, Extent, false);
            Bounds += Origin - Extent;
            Bounds += Origin + Extent;
            FramedLabels.Add(Actor->GetActorLabel());
        }
        if (FramedLabels.Num() == 0)
        {
            return MakeError(
                TEXT("INVALID_PARAMS"),
                TEXT("None of the targetActors were found in the current level."));
        }

        const FVector Center = Bounds.GetCenter();
        double Radius = Bounds.GetExtent().Size();
        if (Radius < 50.0)
        {
            Radius = 50.0;
        }
        FVector Forward = CameraRotation.Vector();
        if (Forward.IsNearlyZero())
        {
            Forward = FVector::ForwardVector;
        }
        Forward.Normalize();

        // The editor viewport's FOV angle is horizontal, at its 90-degree
        // default when it cannot be read back.
        const double Aspect = static_cast<double>(Width) / static_cast<double>(Height);
        const double HalfHorizontal = FMath::DegreesToRadians(45.0);
        const double HalfVertical = FMath::Atan(FMath::Tan(HalfHorizontal) / Aspect);
        const double FitHalfAngle = FMath::Min(HalfVertical, HalfHorizontal);
        const double Distance = Radius / FMath::Tan(FitHalfAngle) * 1.15 + 50.0;
        CameraLocation = Center - Forward * Distance;
        CameraRotation = Forward.Rotation();

        if (ViewportClient)
        {
            ViewportClient->SetViewLocation(CameraLocation);
            ViewportClient->SetViewRotation(CameraRotation);
        }
    }
    else if (!ViewportClient)
    {
        return MakeError(TEXT("NO_ACTIVE_INSTANCE"), TEXT("No active Unreal Editor viewport found."));
    }

    if (ViewportClient && bHasViewMode)
    {
        PreviousViewMode = ViewportClient->GetViewMode();
        ViewportClient->SetViewMode(ViewMode);
        bChangedViewMode = true;
    }

    FActorSpawnParameters SpawnParams;
    SpawnParams.ObjectFlags = RF_Transient;
    SpawnParams.SpawnCollisionHandlingOverride = ESpawnActorCollisionHandlingMethod::AlwaysSpawn;
    ASceneCapture2D* CaptureActor = World->SpawnActor<ASceneCapture2D>(
        FVector::ZeroVector, FRotator::ZeroRotator, SpawnParams);
    if (!CaptureActor)
    {
        if (bChangedViewMode && ViewportClient)
        {
            ViewportClient->SetViewMode(PreviousViewMode);
        }
        return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to spawn the capture actor."));
    }
    CaptureActor->SetActorLocationAndRotation(CameraLocation, CameraRotation);

    USceneCaptureComponent2D* CaptureComponent = CaptureActor->GetCaptureComponent2D();
    CaptureComponent->CaptureSource = ESceneCaptureSource::SCS_FinalColorLDR;
    ApplyViewMode(ViewMode, true, CaptureComponent->ShowFlags);
    FString CaptureMode = TEXT("single");
    Args->TryGetStringField(TEXT("mode"), CaptureMode);

    const FString Dir = ArtifactDir.IsEmpty() ? FPaths::ScreenShotDir() : ArtifactDir;
    IFileManager::Get().MakeDirectory(*Dir, true);

    auto CaptureFrame = [&](EViewModeIndex ModeToUse, const FVector& CamLoc, const FRotator& CamRot, int32 CapW, int32 CapH, TArray<FColor>& OutPixels) -> bool
    {
        CaptureActor->SetActorLocationAndRotation(CamLoc, CamRot);
        ApplyViewMode(ModeToUse, true, CaptureComponent->ShowFlags);
        UTextureRenderTarget2D* RT = NewObject<UTextureRenderTarget2D>(CaptureActor);
        RT->InitCustomFormat(static_cast<uint32>(CapW), static_cast<uint32>(CapH), PF_B8G8R8A8, false);
        CaptureComponent->TextureTarget = RT;
        CaptureComponent->CaptureScene();
        FTextureRenderTargetResource* Res = RT->GameThread_GetRenderTargetResource();
        const bool bOk = Res && Res->ReadPixels(OutPixels, FReadSurfaceDataFlags());
        if (bOk)
        {
            for (FColor& P : OutPixels)
            {
                P.A = 255;
            }
        }
        return bOk;
    };

    if (CaptureMode.Equals(TEXT("contact_sheet"), ESearchCase::IgnoreCase))
    {
        const int32 TileW = FMath::Max(128, Width / 2);
        const int32 TileH = FMath::Max(128, Height / 2);
        const EViewModeIndex Modes[4] = { VMI_Lit, VMI_Unlit, VMI_Wireframe, VMI_CollisionVisibility };
        TArray<FColor> Sheet;
        Sheet.SetNumZeroed((TileW * 2) * (TileH * 2));
        for (int32 Idx = 0; Idx < 4; ++Idx)
        {
            TArray<FColor> Tile;
            if (!CaptureFrame(Modes[Idx], CameraLocation, CameraRotation, TileW, TileH, Tile))
            {
                World->DestroyActor(CaptureActor, false, true);
                if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);
                return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to capture contact sheet tile."));
            }
            const int32 Col = Idx % 2;
            const int32 Row = Idx / 2;
            for (int32 Y = 0; Y < TileH; ++Y)
            {
                const int32 DstRow = (Row * TileH + Y) * (TileW * 2) + (Col * TileW);
                const int32 SrcRow = Y * TileW;
                FMemory::Memcpy(&Sheet[DstRow], &Tile[SrcRow], TileW * sizeof(FColor));
            }
        }
        World->DestroyActor(CaptureActor, false, true);
        if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);

        TArray64<uint8> PngBytes;
        FImageUtils::PNGCompressImageArray(TileW * 2, TileH * 2, Sheet, PngBytes);
        const FString SheetPath = FPaths::Combine(Dir, TEXT("contact_sheet.png"));
        if (!FFileHelper::SaveArrayToFile(PngBytes, *SheetPath))
        {
            return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to write contact_sheet.png."));
        }
        TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
        Data->SetStringField(TEXT("path"), SheetPath);
        Data->SetStringField(TEXT("mode"), TEXT("contact_sheet"));
        Data->SetNumberField(TEXT("width"), TileW * 2);
        Data->SetNumberField(TEXT("height"), TileH * 2);
        TSharedRef<FJsonObject> Artifact = MakeShared<FJsonObject>();
        Artifact->SetStringField(TEXT("kind"), TEXT("image/png"));
        Artifact->SetStringField(TEXT("path"), SheetPath);
        Artifact->SetStringField(TEXT("label"), TEXT("Unreal Contact Sheet (Lit, Unlit, Wireframe, Collision)"));
        TSharedRef<FJsonObject> Result = MakeOk(Data);
        Result->SetArrayField(TEXT("artifacts"), { MakeShared<FJsonValueObject>(Artifact) });
        return Result;
    }

    if (CaptureMode.Equals(TEXT("before_after"), ESearchCase::IgnoreCase))
    {
        FString BeforePath;
        if (!Args->TryGetStringField(TEXT("beforeImagePath"), BeforePath) || !FPaths::FileExists(BeforePath))
        {
            World->DestroyActor(CaptureActor, false, true);
            if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);
            return MakeError(TEXT("INVALID_PARAMS"), TEXT("before_after mode requires an existing beforeImagePath PNG."));
        }
        TArray<FColor> AfterPixels;
        const bool bAfterOk = CaptureFrame(ViewMode, CameraLocation, CameraRotation, Width, Height, AfterPixels);
        World->DestroyActor(CaptureActor, false, true);
        if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);
        if (!bAfterOk)
        {
            return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to capture after-edit frame."));
        }
        TArray<uint8> BeforeFileBytes;
        if (!FFileHelper::LoadFileToArray(BeforeFileBytes, *BeforePath))
        {
            return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to read beforeImagePath PNG."));
        }
        IImageWrapperModule& ImageWrapperModule = FModuleManager::LoadModuleChecked<IImageWrapperModule>(FName("ImageWrapper"));
        TSharedPtr<IImageWrapper> PngWrapper = ImageWrapperModule.CreateImageWrapper(EImageFormat::PNG);
        TArray<uint8> RawBefore;
        if (!PngWrapper.IsValid() || !PngWrapper->SetCompressed(BeforeFileBytes.GetData(), BeforeFileBytes.Num()) || !PngWrapper->GetRaw(ERGBFormat::BGRA, 8, RawBefore))
        {
            return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to decode beforeImagePath PNG."));
        }
        const int32 BeforeW = PngWrapper->GetWidth();
        const int32 BeforeH = PngWrapper->GetHeight();
        const int32 OutW = Width * 2;
        const int32 OutH = Height;
        TArray<FColor> SideBySide;
        SideBySide.SetNumZeroed(OutW * OutH);
        const int32 CopyW = FMath::Min(BeforeW, Width);
        const int32 CopyH = FMath::Min(BeforeH, Height);
        for (int32 Y = 0; Y < CopyH; ++Y)
        {
            FMemory::Memcpy(&SideBySide[Y * OutW], &RawBefore[(Y * BeforeW) * 4], CopyW * sizeof(FColor));
        }
        for (int32 Y = 0; Y < Height; ++Y)
        {
            FMemory::Memcpy(&SideBySide[Y * OutW + Width], &AfterPixels[Y * Width], Width * sizeof(FColor));
        }
        TArray64<uint8> DiffPng;
        FImageUtils::PNGCompressImageArray(OutW, OutH, SideBySide, DiffPng);
        const FString DiffPath = FPaths::Combine(Dir, TEXT("before_after.png"));
        if (!FFileHelper::SaveArrayToFile(DiffPng, *DiffPath))
        {
            return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to write before_after.png."));
        }
        TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
        Data->SetStringField(TEXT("path"), DiffPath);
        Data->SetStringField(TEXT("mode"), TEXT("before_after"));
        Data->SetNumberField(TEXT("width"), OutW);
        Data->SetNumberField(TEXT("height"), OutH);
        TSharedRef<FJsonObject> Artifact = MakeShared<FJsonObject>();
        Artifact->SetStringField(TEXT("kind"), TEXT("image/png"));
        Artifact->SetStringField(TEXT("path"), DiffPath);
        Artifact->SetStringField(TEXT("label"), TEXT("Unreal Before / After Comparison"));
        TSharedRef<FJsonObject> Result = MakeOk(Data);
        Result->SetArrayField(TEXT("artifacts"), { MakeShared<FJsonValueObject>(Artifact) });
        return Result;
    }

    if (CaptureMode.Equals(TEXT("turntable"), ESearchCase::IgnoreCase))
    {
        int32 Frames = 20;
        Args->TryGetNumberField(TEXT("frames"), Frames);
        Frames = FMath::Clamp(Frames, 8, 48);
        FString Fmt = TEXT("mp4");
        Args->TryGetStringField(TEXT("format"), Fmt);
        Fmt = Fmt.Equals(TEXT("gif"), ESearchCase::IgnoreCase) ? TEXT("gif") : TEXT("mp4");

        const FVector OrbitCenter = CameraLocation + CameraRotation.Vector() * 400.0;
        const FVector OrbitOffset = CameraLocation - OrbitCenter;
        for (int32 i = 0; i < Frames; ++i)
        {
            const float YawDeg = (360.0f * static_cast<float>(i)) / static_cast<float>(Frames);
            const FVector Pos = OrbitCenter + OrbitOffset.RotateAngleAxis(YawDeg, FVector::UpVector);
            const FRotator Rot = (OrbitCenter - Pos).Rotation();
            TArray<FColor> FramePixels;
            if (!CaptureFrame(ViewMode, Pos, Rot, Width, Height, FramePixels))
            {
                World->DestroyActor(CaptureActor, false, true);
                if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);
                return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to capture turntable frame."));
            }
            TArray64<uint8> FramePng;
            FImageUtils::PNGCompressImageArray(Width, Height, FramePixels, FramePng);
            const FString FramePath = FPaths::Combine(Dir, FString::Printf(TEXT("frame_%03d.png"), i));
            if (!FFileHelper::SaveArrayToFile(FramePng, *FramePath))
            {
                World->DestroyActor(CaptureActor, false, true);
                if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);
                return MakeError(TEXT("EXECUTION_ERROR"), FString::Printf(TEXT("Failed to write turntable frame %s."), *FramePath));
            }
        }
        World->DestroyActor(CaptureActor, false, true);
        if (bChangedViewMode && ViewportClient) ViewportClient->SetViewMode(PreviousViewMode);

        const FString OutMedia = FPaths::Combine(Dir, FString::Printf(TEXT("turntable.%s"), *Fmt));
        const FString Pattern = FPaths::Combine(Dir, TEXT("frame_%03d.png"));
        const FString FfmpegArgs = Fmt.Equals(TEXT("gif"))
            ? FString::Printf(TEXT("-y -framerate 12 -i \"%s\" -vf \"fps=12,scale=640:-1:flags=lanczos\" \"%s\""), *Pattern, *OutMedia)
            : FString::Printf(TEXT("-y -framerate 12 -i \"%s\" -c:v libx264 -pix_fmt yuv420p -movflags +faststart \"%s\""), *Pattern, *OutMedia);
        int32 ReturnCode = -1;
        FString StdOut;
        FString StdErr;
#if PLATFORM_WINDOWS
        const bool bRan = FPlatformProcess::ExecProcess(TEXT("ffmpeg"), *FfmpegArgs, &ReturnCode, &StdOut, &StdErr);
#else
        const FString EnvArgs = FString::Printf(TEXT("ffmpeg %s"), *FfmpegArgs);
        const bool bRan = FPlatformProcess::ExecProcess(TEXT("/usr/bin/env"), *EnvArgs, &ReturnCode, &StdOut, &StdErr);
#endif
        if (!bRan || ReturnCode != 0)
        {
            return MakeError(
                TEXT("EXECUTION_ERROR"),
                FString::Printf(TEXT("ffmpeg is required on PATH for turntable captures and failed (exit %d): %s"), ReturnCode, *StdErr));
        }
        TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
        Data->SetStringField(TEXT("path"), OutMedia);
        Data->SetStringField(TEXT("mode"), TEXT("turntable"));
        Data->SetNumberField(TEXT("frames"), Frames);
        Data->SetStringField(TEXT("format"), Fmt);
        TSharedRef<FJsonObject> Artifact = MakeShared<FJsonObject>();
        Artifact->SetStringField(TEXT("kind"), Fmt.Equals(TEXT("gif")) ? TEXT("image/gif") : TEXT("video/mp4"));
        Artifact->SetStringField(TEXT("path"), OutMedia);
        Artifact->SetStringField(TEXT("label"), FString::Printf(TEXT("Unreal Turntable (%d frames, %s)"), Frames, *Fmt.ToUpper()));
        TSharedRef<FJsonObject> Result = MakeOk(Data);
        Result->SetArrayField(TEXT("artifacts"), { MakeShared<FJsonValueObject>(Artifact) });
        return Result;
    }

    TArray<FColor> Pixels;
    const bool bReadOk = CaptureFrame(ViewMode, CameraLocation, CameraRotation, Width, Height, Pixels);
    World->DestroyActor(CaptureActor, false, true);

    if (bChangedViewMode && ViewportClient)
    {
        ViewportClient->SetViewMode(PreviousViewMode);
    }
    if (!bReadOk)
    {
        return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to read pixels from the scene capture."));
    }

    TArray64<uint8> PngBytes;
    FImageUtils::PNGCompressImageArray(Width, Height, Pixels, PngBytes);

    const FString OutPath = FPaths::Combine(Dir, TEXT("viewport.png"));
    if (!FFileHelper::SaveArrayToFile(PngBytes, *OutPath))
    {
        return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to write viewport screenshot PNG."));
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetStringField(TEXT("path"), OutPath);
    Data->SetStringField(TEXT("mode"), TEXT("single"));
    Data->SetNumberField(TEXT("width"), Width);
    Data->SetNumberField(TEXT("height"), Height);
    if (FramedLabels.Num() > 0)
    {
        TArray<TSharedPtr<FJsonValue>> Labels;
        for (const FString& Label : FramedLabels)
        {
            Labels.Add(MakeShared<FJsonValueString>(Label));
        }
        Data->SetArrayField(TEXT("framedActors"), Labels);
    }

    TSharedRef<FJsonObject> Artifact = MakeShared<FJsonObject>();
    Artifact->SetStringField(TEXT("kind"), TEXT("image/png"));
    Artifact->SetStringField(TEXT("path"), OutPath);
    Artifact->SetStringField(TEXT("label"), TEXT("Unreal Viewport"));

    TSharedRef<FJsonObject> Result = MakeOk(Data);
    Result->SetArrayField(TEXT("artifacts"), { MakeShared<FJsonValueObject>(Artifact) });
    return Result;
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleManageActors(
    const TSharedRef<FJsonObject>& Args,
    const FString& UndoLabel)
{
    UWorld* World = GetEditorWorld();
    if (!World)
    {
        return MakeError(TEXT("NO_ACTIVE_INSTANCE"), TEXT("No active editor world."));
    }

    FString Action;
    if (!Args->TryGetStringField(TEXT("action"), Action))
    {
        return MakeError(TEXT("INVALID_PARAMS"), TEXT("unreal_manage_actors requires `action`."));
    }

    const FString EffectiveUndo = UndoLabel.IsEmpty()
        ? FString::Printf(TEXT("Switch: unreal_manage_actors (%s)"), *Action)
        : UndoLabel;
    FScopedTransaction Transaction(FText::FromString(EffectiveUndo));

    if (Action == TEXT("spawn"))
    {
        FVector Loc = FVector::ZeroVector;
        JsonToVec(Args, TEXT("location"), Loc);
        FVector RotVec = FVector::ZeroVector;
        JsonToVec(Args, TEXT("rotation"), RotVec);
        FRotator Rot(RotVec.X, RotVec.Y, RotVec.Z);

        FString ActorClassStr;
        Args->TryGetStringField(TEXT("actorClass"), ActorClassStr);
        FString MeshPath;
        for (const TCHAR* FieldName : {TEXT("meshPath"), TEXT("staticMesh"), TEXT("mesh")})
        {
            if (Args->TryGetStringField(FieldName, MeshPath) && !MeshPath.IsEmpty())
            {
                break;
            }
            MeshPath.Empty();
        }

        UClass* SpawnClass = AStaticMeshActor::StaticClass();
        UStaticMesh* Mesh = MeshPath.IsEmpty() ? nullptr : LoadStaticMeshByPath(MeshPath);
        if (!MeshPath.IsEmpty() && !Mesh)
        {
            return MakeError(
                TEXT("INVALID_PARAMS"),
                FString::Printf(TEXT("Static mesh asset not found: %s"), *MeshPath));
        }
        if (!Mesh && !ActorClassStr.IsEmpty())
        {
            if (UClass* LoadedClass = LoadActorClassByName(ActorClassStr))
            {
                SpawnClass = LoadedClass;
            }
            else if ((Mesh = LoadStaticMeshByPath(ActorClassStr)) != nullptr)
            {
                SpawnClass = AStaticMeshActor::StaticClass();
            }
            else
            {
                return MakeError(
                    TEXT("INVALID_PARAMS"),
                    FString::Printf(
                        TEXT("actorClass '%s' is neither an actor class nor a static mesh asset."),
                        *ActorClassStr));
            }
        }

        FActorSpawnParameters SpawnParams;
        AActor* Spawned = World->SpawnActor<AActor>(SpawnClass, Loc, Rot, SpawnParams);
        if (!Spawned)
        {
            return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to spawn actor."));
        }
        FString Label;
        if (Args->TryGetStringField(TEXT("label"), Label) && !Label.IsEmpty())
        {
            Spawned->SetActorLabel(Label);
        }
        FVector Scale = FVector::OneVector;
        if (JsonToVec(Args, TEXT("scale"), Scale))
        {
            Spawned->SetActorScale3D(Scale);
        }
        if (Mesh)
        {
            if (UStaticMeshComponent* MeshComponent =
                    Spawned->FindComponentByClass<UStaticMeshComponent>())
            {
                MeshComponent->Modify();
                MeshComponent->SetStaticMesh(Mesh);
            }
        }
        FString MaterialPath;
        if (Args->TryGetStringField(TEXT("materialPath"), MaterialPath) && !MaterialPath.IsEmpty())
        {
            if (UMaterialInterface* Material =
                    LoadObject<UMaterialInterface>(nullptr, *WithObjectName(MaterialPath)))
            {
                if (UStaticMeshComponent* MeshComponent =
                        Spawned->FindComponentByClass<UStaticMeshComponent>())
                {
                    MeshComponent->Modify();
                    MeshComponent->SetMaterial(0, Material);
                }
            }
        }

        TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
        Data->SetStringField(TEXT("spawned"), Spawned->GetActorLabel());
        if (Mesh)
        {
            Data->SetStringField(TEXT("mesh"), Mesh->GetPathName());
        }
        return MakeOk(Data, EffectiveUndo);
    }

    TSet<FString> TargetSet;
    const TArray<TSharedPtr<FJsonValue>>* TargetsArr = nullptr;
    if (Args->TryGetArrayField(TEXT("targets"), TargetsArr) && TargetsArr)
    {
        for (const auto& Val : *TargetsArr)
        {
            TargetSet.Add(Val->AsString());
        }
    }

    TArray<AActor*> Matched;
    for (TActorIterator<AActor> It(World); It; ++It)
    {
        AActor* Actor = *It;
        if (IsValid(Actor) && (TargetSet.Contains(Actor->GetActorLabel()) || TargetSet.Contains(Actor->GetName())))
        {
            Matched.Add(Actor);
        }
    }
    if (Matched.Num() == 0)
    {
        return MakeError(TEXT("INVALID_PARAMS"), TEXT("No matching actors found in current level."));
    }

    TArray<TSharedPtr<FJsonValue>> Updated;
    if (Action == TEXT("transform"))
    {
        for (AActor* Actor : Matched)
        {
            Actor->Modify();
            FVector Vec;
            if (JsonToVec(Args, TEXT("location"), Vec))
            {
                Actor->SetActorLocation(Vec);
            }
            if (JsonToVec(Args, TEXT("rotation"), Vec))
            {
                Actor->SetActorRotation(FRotator(Vec.X, Vec.Y, Vec.Z));
            }
            if (JsonToVec(Args, TEXT("scale"), Vec))
            {
                Actor->SetActorScale3D(Vec);
            }
            Updated.Add(MakeShared<FJsonValueString>(Actor->GetActorLabel()));
        }
    }
    else if (Action.Equals(TEXT("delete"), ESearchCase::CaseSensitive))
    {
        for (AActor* Actor : Matched)
        {
            Updated.Add(MakeShared<FJsonValueString>(Actor->GetActorLabel()));
            World->EditorDestroyActor(Actor, true);
        }
    }
    else if (Action == TEXT("set_tags"))
    {
        const TArray<TSharedPtr<FJsonValue>>* TagsArr = nullptr;
        if (Args->TryGetArrayField(TEXT("tags"), TagsArr) && TagsArr)
        {
            for (AActor* Actor : Matched)
            {
                Actor->Modify();
                Actor->Tags.Reset();
                for (const auto& V : *TagsArr)
                {
                    Actor->Tags.Add(*V->AsString());
                }
                Updated.Add(MakeShared<FJsonValueString>(Actor->GetActorLabel()));
            }
        }
    }
    else if (Action == TEXT("rename"))
    {
        FString NewLabel;
        if (!Args->TryGetStringField(TEXT("label"), NewLabel) || NewLabel.IsEmpty())
        {
            return MakeError(
                TEXT("INVALID_PARAMS"),
                TEXT("unreal_manage_actors rename requires `label`."));
        }
        for (AActor* Actor : Matched)
        {
            Actor->Modify();
            Actor->SetActorLabel(NewLabel);
            Updated.Add(MakeShared<FJsonValueString>(Actor->GetActorLabel()));
        }
    }
    else if (Action == TEXT("set_property"))
    {
        FString PropertyName;
        if (!Args->TryGetStringField(TEXT("propertyName"), PropertyName) || PropertyName.IsEmpty())
        {
            return MakeError(
                TEXT("INVALID_PARAMS"),
                TEXT("unreal_manage_actors set_property requires `propertyName`."));
        }
        if (!Args->HasField(TEXT("propertyValue")))
        {
            return MakeError(
                TEXT("INVALID_PARAMS"),
                TEXT("unreal_manage_actors set_property requires `propertyValue`."));
        }
        const TSharedPtr<FJsonValue> PropertyValue = Args->TryGetField(TEXT("propertyValue"));
        for (AActor* Actor : Matched)
        {
            FString Error;
            if (!SetActorPropertyByName(Actor, PropertyName, PropertyValue, Error))
            {
                return MakeError(TEXT("INVALID_PARAMS"), Error);
            }
            Updated.Add(MakeShared<FJsonValueString>(Actor->GetActorLabel()));
        }
    }
    else
    {
        return MakeError(TEXT("INVALID_PARAMS"), FString::Printf(TEXT("Unsupported actor action: %s"), *Action));
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetArrayField(TEXT("updated"), Updated);
    return MakeOk(Data, EffectiveUndo);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleBlueprintInspect(const TSharedRef<FJsonObject>& Args)
{
    FString AssetPath;
    if (!Args->TryGetStringField(TEXT("assetPath"), AssetPath))
    {
        return MakeError(TEXT("INVALID_PARAMS"), TEXT("unreal_blueprint_inspect requires `assetPath`."));
    }

    UBlueprint* BP = LoadObject<UBlueprint>(nullptr, *AssetPath);
    if (!BP)
    {
        return MakeError(TEXT("INVALID_PARAMS"), FString::Printf(TEXT("Blueprint not found: %s"), *AssetPath));
    }

    TArray<TSharedPtr<FJsonValue>> Vars;
    for (const FBPVariableDescription& Var : BP->NewVariables)
    {
        TSharedRef<FJsonObject> VObj = MakeShared<FJsonObject>();
        VObj->SetStringField(TEXT("name"), Var.VarName.ToString());
        VObj->SetStringField(TEXT("category"), Var.Category.ToString());
        Vars.Add(MakeShared<FJsonValueObject>(VObj));
    }

    TArray<TSharedPtr<FJsonValue>> Graphs;
    for (UEdGraph* Graph : BP->FunctionGraphs)
    {
        if (Graph)
        {
            Graphs.Add(MakeShared<FJsonValueString>(Graph->GetName()));
        }
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetStringField(TEXT("name"), BP->GetName());
    Data->SetStringField(TEXT("parentClass"), BP->ParentClass ? BP->ParentClass->GetName() : TEXT("None"));
    Data->SetNumberField(TEXT("status"), static_cast<int32>(BP->Status));
    Data->SetArrayField(TEXT("variables"), Vars);
    Data->SetArrayField(TEXT("functions"), Graphs);
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleControlPie(const TSharedRef<FJsonObject>& Args)
{
    FString Action;
    if (!Args->TryGetStringField(TEXT("action"), Action))
    {
        return MakeError(TEXT("INVALID_PARAMS"), TEXT("unreal_control_pie requires `action`."));
    }

    if (Action == TEXT("start") && GEditor && !GEditor->PlayWorld)
    {
        FRequestPlaySessionParams Params;
        GEditor->RequestPlaySession(Params);
    }
    else if (Action == TEXT("stop") && GEditor && GEditor->PlayWorld)
    {
        GEditor->RequestEndPlayMap();
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetBoolField(TEXT("isPieActive"), GEditor && GEditor->PlayWorld != nullptr);
    return MakeOk(Data);
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleExecPython(const FString& Code, const FString& UndoLabel)
{
    IPythonScriptPlugin* Python = IPythonScriptPlugin::Get();
    if (!Python || !Python->IsPythonAvailable())
    {
        return MakeError(TEXT("EXECUTION_ERROR"), TEXT("PythonScriptPlugin is not enabled in this Unreal project."));
    }

    const FString EffectiveUndo = UndoLabel.IsEmpty() ? TEXT("Switch: unreal_exec_python") : UndoLabel;
    FScopedTransaction Transaction(FText::FromString(EffectiveUndo));

    static const FString ResultMarker = TEXT("__SWITCH_RESULT__:");
    const FString EscapedCode = FString::Printf(TEXT("\"%s\""), *Code.ReplaceCharWithEscapedChar());
    const FString WrappedCode = FString::Printf(
        TEXT("import json, unreal\n"
             "_ns = {'unreal': unreal, 'result': None}\n"
             "exec(compile(%s, '<switch_unreal_exec_python>', 'exec'), _ns, _ns)\n"
             "print('%s' + json.dumps(_ns.get('result'), default=str))\n"),
        *EscapedCode,
        *ResultMarker);

    FPythonCommandEx Cmd;
    Cmd.Command = WrappedCode;
    Cmd.ExecutionMode = EPythonCommandExecutionMode::ExecuteFile;
    Cmd.FileExecutionScope = EPythonFileExecutionScope::Private;

    const bool bSuccess = Python->ExecPythonCommandEx(Cmd);

    FString JoinedLogs;
    FString ParsedResultJson;
    for (const FPythonLogOutputEntry& Entry : Cmd.LogOutput)
    {
        const FString Trimmed = Entry.Output.TrimStartAndEnd();
        if (Trimmed.StartsWith(ResultMarker))
        {
            ParsedResultJson = Trimmed.Mid(ResultMarker.Len());
            continue;
        }
        JoinedLogs += Entry.Output + TEXT("\n");
    }

    if (!bSuccess)
    {
        const FString Message = Cmd.CommandResult +
            TEXT(" (Any partial edits were recorded in one Undo step; press Ctrl+Z to revert.)");
        TSharedRef<FJsonObject> Err = MakeError(TEXT("EXECUTION_ERROR"), Message);
        Err->SetStringField(TEXT("logs"), JoinedLogs.TrimEnd());
        return Err;
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    if (!ParsedResultJson.IsEmpty())
    {
        TSharedPtr<FJsonValue> ParsedVal;
        TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(ParsedResultJson);
        if (FJsonSerializer::Deserialize(Reader, ParsedVal) && ParsedVal.IsValid())
        {
            Data->SetField(TEXT("result"), ParsedVal);
        }
        else
        {
            Data->SetStringField(TEXT("result"), ParsedResultJson);
        }
    }
    else
    {
        Data->SetField(TEXT("result"), MakeShared<FJsonValueNull>());
    }

    TSharedRef<FJsonObject> Ok = MakeOk(Data, EffectiveUndo);
    if (!JoinedLogs.IsEmpty())
    {
        Ok->SetStringField(TEXT("logs"), JoinedLogs.TrimEnd());
    }
    return Ok;
}

TSharedRef<FJsonObject> FSwitchToolDispatcher::HandleViaPythonHelper(
    const FString& ToolName,
    const TSharedRef<FJsonObject>& Args,
    const FString& UndoLabel,
    const FString& WorkingDir)
{
    FString ArgsJson;
    TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&ArgsJson);
    FJsonSerializer::Serialize(Args, Writer);

    const FString EscapedArgs = FString::Printf(TEXT("\"%s\""), *ArgsJson.ReplaceCharWithEscapedChar());
    const FString EscapedTool = FString::Printf(TEXT("\"%s\""), *ToolName);
    const FString EscapedWorkingDir = FString::Printf(TEXT("\"%s\""), *WorkingDir.ReplaceCharWithEscapedChar());

    const FString Script = FString::Printf(
        TEXT("import json, os, unreal\n"
             "args = json.loads(%s)\n"
             "tool = %s\n"
             "working_dir = %s\n"
             "if tool == 'unreal_import_asset':\n"
             "    src = args['sourcePath']\n"
             "    if working_dir and not os.path.isabs(src):\n"
             "        src = os.path.normpath(os.path.join(working_dir, src))\n"
             "    dest = args['destinationPath']\n"
             "    asset_name = args.get('assetName')\n"
             "    collision_preset = args.get('collisionPreset', 'default')\n"
             "    generate_lods = bool(args.get('generateLods', True))\n"
             "    if src.lower().endswith('.json'):\n"
             "        if not os.path.isfile(src):\n"
             "            raise FileNotFoundError(f'Asset manifest not found: {src}')\n"
             "        with open(src, 'r', encoding='utf-8') as f:\n"
             "            manifest = json.loads(f.read())\n"
             "        src = os.path.join(os.path.dirname(src), manifest['export_file'])\n"
             "        target_unreal = manifest.get('target_unreal_path')\n"
             "        if target_unreal:\n"
             "            if not asset_name:\n"
             "                asset_name = os.path.basename(target_unreal.rstrip('/'))\n"
             "            dest = os.path.dirname(target_unreal.rstrip('/'))\n"
             "        if 'collisionPreset' not in args and manifest.get('collision'):\n"
             "            collision_preset = manifest['collision']\n"
             "        if 'generateLods' not in args and 'generate_lods' in manifest:\n"
             "            generate_lods = bool(manifest['generate_lods'])\n"
             "    if not os.path.isfile(src):\n"
             "        raise FileNotFoundError(f'Source asset file not found: {src}')\n"
             "    task = unreal.AssetImportTask()\n"
             "    task.filename = src\n"
             "    task.destination_path = dest\n"
             "    if asset_name:\n"
             "        task.destination_name = str(asset_name)\n"
             "    task.replace_existing = bool(args.get('replaceExisting', False))\n"
             "    task.automated = True\n"
             "    task.save = True\n"
             "    if src.lower().endswith('.fbx'):\n"
             "        opts = unreal.FbxImportUI()\n"
             "        sm_data = opts.static_mesh_import_data\n"
             "        if sm_data is not None:\n"
             "            if hasattr(sm_data, 'import_mesh_lo_ds'):\n"
             "                sm_data.import_mesh_lo_ds = generate_lods\n"
             "            if hasattr(sm_data, 'auto_generate_collision'):\n"
             "                sm_data.auto_generate_collision = collision_preset != 'complex_as_simple'\n"
             "        task.options = opts\n"
             "    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])\n"
             "    imported = list(task.imported_object_paths)\n"
             "    if not imported:\n"
             "        raise RuntimeError(f'Import failed or produced no assets for {src} -> {dest}')\n"
             "    if collision_preset != 'default':\n"
             "        for path in imported:\n"
             "            loaded = unreal.EditorAssetLibrary.load_asset(path)\n"
             "            if isinstance(loaded, unreal.StaticMesh):\n"
             "                body_setup = loaded.get_editor_property('body_setup')\n"
             "                if body_setup is not None and collision_preset == 'complex_as_simple':\n"
             "                    body_setup.set_editor_property('collision_trace_flag', unreal.CollisionTraceFlag.CTF_USE_COMPLEX_AS_SIMPLE)\n"
             "                    loaded.modify()\n"
             "    result = {'imported': imported, 'destinationPath': dest, 'assetName': asset_name, 'generateLods': generate_lods, 'collisionPreset': collision_preset}\n"
             "elif tool == 'unreal_manage_materials':\n"
             "    action = args.get('action')\n"
             "    mat_path = args['materialPath']\n"
             "    mat = unreal.EditorAssetLibrary.load_asset(mat_path)\n"
             "    if mat is None:\n"
             "        raise RuntimeError(f'Material asset not found: {mat_path}')\n"
             "    if action == 'set_parameters':\n"
             "        mel = unreal.MaterialEditingLibrary\n"
             "        for k, v in (args.get('scalarParams') or {}).items():\n"
             "            if not mel.set_material_instance_scalar_parameter_value(mat, k, float(v)):\n"
             "                raise RuntimeError(f'Failed to set scalar parameter {k!r} on {mat_path}')\n"
             "        for k, v in (args.get('vectorParams') or {}).items():\n"
             "            if not mel.set_material_instance_vector_parameter_value(mat, k, unreal.LinearColor(v[0], v[1], v[2], v[3])):\n"
             "                raise RuntimeError(f'Failed to set vector parameter {k!r} on {mat_path}')\n"
             "        for k, v in (args.get('textureParams') or {}).items():\n"
             "            tex = unreal.EditorAssetLibrary.load_asset(v)\n"
             "            if tex is None:\n"
             "                raise RuntimeError(f'Texture asset not found: {v}')\n"
             "            if not mel.set_material_instance_texture_parameter_value(mat, k, tex):\n"
             "                raise RuntimeError(f'Failed to set texture parameter {k!r} on {mat_path}')\n"
             "        mel.update_material_instance(mat)\n"
             "        result = {'materialPath': mat_path, 'updated': True}\n"
             "    elif action == 'assign_to_actor':\n"
             "        actor_label = args.get('actorLabel')\n"
             "        slot_idx = int(args.get('slotIndex', 0))\n"
             "        actors = [a for a in unreal.EditorLevelLibrary.get_all_level_actors() if a.get_actor_label() == actor_label]\n"
             "        if not actors:\n"
             "            raise RuntimeError(f'Actor not found: {actor_label}')\n"
             "        comp = actors[0].get_component_by_class(unreal.MeshComponent)\n"
             "        if comp is None:\n"
             "            raise RuntimeError(f'Actor has no MeshComponent: {actor_label}')\n"
             "        comp.set_material(slot_idx, mat)\n"
             "        result = {'actorLabel': actor_label, 'materialPath': mat_path, 'slotIndex': slot_idx}\n"
             "    else:\n"
             "        raise NotImplementedError(f'unreal_manage_materials action not implemented: {action}')\n"
             "elif tool == 'unreal_manage_data_assets':\n"
             "    action = args.get('action')\n"
             "    asset_path = args['assetPath']\n"
             "    asset = unreal.EditorAssetLibrary.load_asset(asset_path)\n"
             "    if asset is None:\n"
             "        raise RuntimeError(f'Asset not found: {asset_path}')\n"
             "    if action == 'set_properties':\n"
             "        asset.modify()\n"
             "        for k, v in (args.get('values') or {}).items():\n"
             "            asset.set_editor_property(k, v)\n"
             "        result = {'assetPath': asset_path, 'updatedKeys': list((args.get('values') or {}).keys())}\n"
             "    else:\n"
             "        raise NotImplementedError(f'unreal_manage_data_assets action not implemented: {action}')\n"
             "elif tool == 'unreal_run_build_or_compile':\n"
             "    target = args.get('target')\n"
             "    if target == 'save_all':\n"
             "        if not unreal.EditorLoadingAndSavingUtils.save_dirty_packages(True, True):\n"
             "            raise RuntimeError('Failed to save one or more dirty packages (check read-only/source-control status).')\n"
             "        result = {'saved': True}\n"
             "    elif target == 'blueprint':\n"
             "        bp_path = args.get('assetPath')\n"
             "        if not bp_path:\n"
             "            raise RuntimeError('blueprint target requires assetPath')\n"
             "        bp = unreal.EditorAssetLibrary.load_asset(bp_path)\n"
             "        if bp is None:\n"
             "            raise RuntimeError(f'Blueprint not found: {bp_path}')\n"
             "        unreal.BlueprintEditorLibrary.compile_blueprint(bp)\n"
             "        result = {'compiled': bp_path}\n"
             "    else:\n"
             "        raise NotImplementedError(f'unreal_run_build_or_compile target not implemented: {target}')\n"
             "else:\n"
             "    raise NotImplementedError(f'Tool not implemented: {tool}')\n"),
        *EscapedArgs,
        *EscapedTool,
        *EscapedWorkingDir);

    return HandleExecPython(Script, UndoLabel);
}

#undef LOCTEXT_NAMESPACE
