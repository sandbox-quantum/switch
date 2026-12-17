#include "SwitchToolDispatcher.h"

#include "AssetRegistry/AssetRegistryModule.h"
#include "ContentBrowserModule.h"
#include "Editor.h"
#include "Engine/Blueprint.h"
#include "Engine/Selection.h"
#include "Engine/StaticMeshActor.h"
#include "EngineUtils.h"
#include "IContentBrowserSingleton.h"
#include "IPythonScriptPlugin.h"
#include "ImageUtils.h"
#include "LevelEditor.h"
#include "LevelEditorViewport.h"
#include "Misc/EngineVersion.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "ScopedTransaction.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "ShaderCompiler.h"
#include "UnrealClient.h"

#define LOCTEXT_NAMESPACE "SwitchUnrealBridge"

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

    if (Filtered.Num() > MaxLines)
    {
        Filtered.RemoveAt(0, Filtered.Num() - MaxLines);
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
        return HandleViaPythonHelper(ToolName, Args, UndoLabel);
    }

    return MakeError(TEXT("INVALID_PARAMS"), FString::Printf(TEXT("Unknown Unreal tool: %s"), *ToolName));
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
    FViewport* Viewport = GEditor ? GEditor->GetActiveViewport() : nullptr;
    if (!Viewport)
    {
        return MakeError(TEXT("NO_ACTIVE_INSTANCE"), TEXT("No active Unreal Editor viewport found."));
    }

    TArray<FColor> Pixels;
    if (!Viewport->ReadPixels(Pixels))
    {
        return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to read pixels from Unreal Editor viewport."));
    }

    const FIntPoint Size = Viewport->GetSizeXY();
    TArray64<uint8> PngBytes;
    FImageUtils::PNGCompressImageArray(Size.X, Size.Y, Pixels, PngBytes);

    const FString Dir = ArtifactDir.IsEmpty() ? FPaths::ScreenShotDir() : ArtifactDir;
    IFileManager::Get().MakeDirectory(*Dir, true);
    const FString OutPath = FPaths::Combine(Dir, TEXT("viewport.png"));
    if (!FFileHelper::SaveArrayToFile(PngBytes, *OutPath))
    {
        return MakeError(TEXT("EXECUTION_ERROR"), TEXT("Failed to write viewport screenshot PNG."));
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetStringField(TEXT("path"), OutPath);
    Data->SetNumberField(TEXT("width"), Size.X);
    Data->SetNumberField(TEXT("height"), Size.Y);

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

        FActorSpawnParameters SpawnParams;
        AActor* Spawned = World->SpawnActor<AStaticMeshActor>(Loc, Rot, SpawnParams);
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

        TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
        Data->SetStringField(TEXT("spawned"), Spawned->GetActorLabel());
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
    else if (Action == TEXT("delete"))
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

    FPythonCommandEx Cmd;
    Cmd.Command = Code;
    Cmd.ExecutionMode = EPythonCommandExecutionMode::ExecuteFile;
    Cmd.FileExecutionScope = EPythonFileExecutionScope::Private;

    const bool bSuccess = Python->ExecPythonCommandEx(Cmd);

    FString JoinedLogs;
    for (const FPythonLogOutputEntry& Entry : Cmd.LogOutput)
    {
        JoinedLogs += Entry.Output + TEXT("\n");
    }

    if (!bSuccess)
    {
        TSharedRef<FJsonObject> Err = MakeError(TEXT("EXECUTION_ERROR"), Cmd.CommandResult);
        Err->SetStringField(TEXT("logs"), JoinedLogs.TrimEnd());
        return Err;
    }

    TSharedRef<FJsonObject> Data = MakeShared<FJsonObject>();
    Data->SetStringField(TEXT("result"), Cmd.CommandResult);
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
    const FString& UndoLabel)
{
    FString ArgsJson;
    TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&ArgsJson);
    FJsonSerializer::Serialize(Args, Writer);

    const FString Script = FString::Printf(
        TEXT("import json, unreal\n"
             "args = json.loads(%s)\n"
             "tool = %s\n"
             "if tool == 'unreal_import_asset':\n"
             "    task = unreal.AssetImportTask()\n"
             "    task.filename = args['sourcePath']\n"
             "    task.destination_path = args['destinationPath']\n"
             "    task.replace_existing = args.get('replaceExisting', True)\n"
             "    task.automated = True\n"
             "    task.save = True\n"
             "    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])\n"
             "    print(json.dumps({'imported': list(task.imported_object_paths)}))\n"
             "elif tool == 'unreal_run_build_or_compile' and args.get('target') == 'save_all':\n"
             "    unreal.EditorLoadingAndSavingUtils.save_dirty_packages(True, True)\n"
             "    print(json.dumps({'saved': True}))\n"
             "else:\n"
             "    print(json.dumps({'tool': tool, 'args': args}))\n"),
        *FString::Printf(TEXT("\"%s\""), *ArgsJson.ReplaceCharWithEscapedChar()),
        *FString::Printf(TEXT("\"%s\""), *ToolName));

    return HandleExecPython(Script, UndoLabel);
}

#undef LOCTEXT_NAMESPACE
