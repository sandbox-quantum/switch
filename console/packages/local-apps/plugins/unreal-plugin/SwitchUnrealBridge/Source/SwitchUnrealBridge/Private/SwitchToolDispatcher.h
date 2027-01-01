#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"
#include "Misc/OutputDevice.h"

/**
 * Captures recent Unreal Output Log entries in a bounded ring buffer so
 * `unreal_read_logs` and tool responses can inspect Editor diagnostics.
 */
class FSwitchLogCapture final : public FOutputDevice
{
public:
    struct FEntry
    {
        FString Category;
        ELogVerbosity::Type Verbosity;
        FString Message;
    };

    FSwitchLogCapture();
    virtual ~FSwitchLogCapture() override;

    virtual void Serialize(const TCHAR* V, ELogVerbosity::Type Verbosity, const FName& Category) override;

    TArray<FEntry> Tail(int32 MaxLines, const FString& CategoryFilter, const FString& MinSeverity) const;

private:
    mutable FCriticalSection Mutex;
    TArray<FEntry> Buffer;
    static constexpr int32 MaxBufferedLines = 1000;
};

class UAsyncFunctionResultString;

/**
 * Executes all 20 Unreal Engine v1 tool calls on ENamedThreads::GameThread,
 * wrapping scene mutations in FScopedTransaction. The Fab tools are the
 * exception: they start an async UFabToolset call and complete on later ticks
 * (see TryStartFabCall).
 */
class FSwitchToolDispatcher
{
public:
    FSwitchToolDispatcher();
    ~FSwitchToolDispatcher();

    TSharedRef<FJsonObject> Dispatch(const TSharedRef<FJsonObject>& CallParams);

    /**
     * Starts a Fab tool call (`unreal_search_fab_*`, `unreal_get_fab_*`,
     * `unreal_install_fab_listing`, `unreal_fab_sign_in`) by invoking the
     * matching UFabToolset function through reflection, and returns its
     * pending async result for the broker client to poll. Returns nullptr
     * with OutImmediate set when the call already failed (Fab unavailable);
     * nullptr with OutImmediate unset means this is not a Fab tool and the
     * caller should use Dispatch. The caller must immediately hold the
     * returned object (a TStrongObjectPtr) until it completes.
     */
    UAsyncFunctionResultString* TryStartFabCall(
        const TSharedRef<FJsonObject>& CallParams,
        TSharedPtr<FJsonObject>& OutImmediate);

private:
    TSharedRef<FJsonObject> HandleGetState();
    TSharedRef<FJsonObject> HandleGetSelection();
    TSharedRef<FJsonObject> HandleSearchAssets(const TSharedRef<FJsonObject>& Args);
    TSharedRef<FJsonObject> HandleGetLevelActors(const TSharedRef<FJsonObject>& Args);
    TSharedRef<FJsonObject> HandleReadLogs(const TSharedRef<FJsonObject>& Args);
    TSharedRef<FJsonObject> HandleCaptureViewport(const TSharedRef<FJsonObject>& Args, const FString& ArtifactDir);
    TSharedRef<FJsonObject> HandleManageActors(const TSharedRef<FJsonObject>& Args, const FString& UndoLabel);
    TSharedRef<FJsonObject> HandleBlueprintInspect(const TSharedRef<FJsonObject>& Args);
    TSharedRef<FJsonObject> HandleControlPie(const TSharedRef<FJsonObject>& Args);
    TSharedRef<FJsonObject> HandleExecPython(const FString& Code, const FString& UndoLabel);
    TSharedRef<FJsonObject> HandleViaPythonHelper(const FString& ToolName, const TSharedRef<FJsonObject>& Args, const FString& UndoLabel, const FString& WorkingDir);

    static TSharedRef<FJsonObject> MakeOk(const TSharedRef<FJsonObject>& Data, const FString& UndoLabel = FString());
    static TSharedRef<FJsonObject> MakeError(const FString& Code, const FString& Message);

    TUniquePtr<FSwitchLogCapture> LogCapture;
};
