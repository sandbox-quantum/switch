#pragma once

#include "CoreMinimal.h"
#if WITH_SWITCH_FAB_TOOLSET
#include "AsyncFunctionResult/AsyncFunctionResultString.h"
#endif
#include "Containers/Ticker.h"
#include "IWebSocket.h"

class FSwitchToolDispatcher;

/**
 * Manages the loopback WebSocket connection from Unreal Editor to Switch Console's
 * Local Tool Broker using UE's built-in WebSockets and Json modules.
 */
class FSwitchBrokerClient
{
public:
    FSwitchBrokerClient();
    ~FSwitchBrokerClient();

    void Start();
    void Stop();

    bool IsConnected() const { return bConnected; }
    void NotifyStateChanged();

private:
    struct FBrokerDiscovery
    {
        int32 Port = 0;
        FString Token;
    };

    bool TryReadDiscovery(FBrokerDiscovery& OutDiscovery) const;
    TArray<FString> CandidateDiscoveryPaths() const;
    bool TickReconnect(float DeltaTime);
    void Connect(const FBrokerDiscovery& Discovery);
    void SendRegister();
    void SendJson(const TSharedRef<FJsonObject>& Obj);
    void SendToolResponse(const FString& RequestId, const TSharedRef<FJsonObject>& Result);
#if WITH_SWITCH_FAB_TOOLSET
    void TickPendingFabCalls();
#endif
    void HandleIncomingMessage(const FString& Message);

#if WITH_SWITCH_FAB_TOOLSET
    // A Fab tool call started on the dispatcher, answered when its async
    // result completes (polled from the ticker) or times out.
    struct FPendingFabCall
    {
        FString RequestId;
        TStrongObjectPtr<UAsyncFunctionResultString> Result;
        double StartTime = 0.0;
    };
    TArray<FPendingFabCall> PendingFabCalls;
#endif

    FString InstanceId;
    TSharedPtr<IWebSocket> Socket;
    TUniquePtr<FSwitchToolDispatcher> Dispatcher;
    FTSTicker::FDelegateHandle TickerHandle;
    TArray<FTSTicker::FDelegateHandle> PendingToolTickers;
    TSharedRef<TAtomic<bool>> AliveFlag = MakeShared<TAtomic<bool>>(true);
    FDelegateHandle MapOpenedHandle;
    bool bRunning = false;
    bool bConnected = false;
    bool bConnecting = false;
    double NextReconnectTime = 0.0;
};
