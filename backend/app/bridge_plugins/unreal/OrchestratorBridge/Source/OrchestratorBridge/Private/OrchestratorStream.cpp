#include "OrchestratorStream.h"

#include "OrchestratorBridgeSettings.h"

#include "Containers/Ticker.h"
#include "Editor.h"
#include "Framework/Application/SlateApplication.h"
#include "HAL/IConsoleManager.h"
#include "LevelEditorViewport.h"
#include "Misc/CommandLine.h"
#include "Misc/Parse.h"
#include "Modules/ModuleManager.h"

#if WITH_ORCHESTRATOR_PIXELSTREAMING2
#include "IPixelStreaming2EditorModule.h"
#include "IPixelStreaming2Module.h"
#include "IPixelStreaming2Streamer.h"
#include "PixelStreaming2Servers.h"
#endif

namespace OrchestratorStream
{
#if WITH_ORCHESTRATOR_PIXELSTREAMING2

	static const TCHAR* OriginsCVar = TEXT("PixelStreaming2.InternalSignallingServer.AllowedOrigins");
	static const TCHAR* RemoteCVar = TEXT("PixelStreaming2.Editor.UseRemoteSignallingServer");

	static constexpr double StartTimeoutSeconds = 90.0;
	static constexpr double KickIntervalSeconds = 3.0;
	static constexpr int32 MaxKicks = 5;
	static constexpr double StopTimeoutSeconds = 6.0;

	struct FContext
	{
		bool bStartedStream = false;
		bool bStartedServer = false;
		FString Mode;

		bool bOriginsChanged = false;
		FString OldOrigins;
		bool bPortChanged = false;
		int32 OldPort = 0;
		bool bTriedFallbackPort = false;

		TArray<FDone> Waiters;
		FTSTicker::FDelegateHandle StartTicker;
		bool bPrepared = false;
		double StartedAt = 0.0;
		double LastKick = 0.0;
		int32 Kicks = 0;
		EPixelStreaming2EditorStreamTypes Type = EPixelStreaming2EditorStreamTypes::Editor;

		FTSTicker::FDelegateHandle StopTicker;
		double StopRequestedAt = 0.0;
	};

	static FContext& Ctx()
	{
		static FContext Context;
		return Context;
	}

	bool IsAvailable()
	{
		return !IsRunningCommandlet()
			&& FSlateApplication::IsInitialized()
			&& IPixelStreaming2EditorModule::IsAvailable()
			&& IPixelStreaming2Module::IsAvailable();
	}

	static bool IsRemoteSignalling()
	{
		const IConsoleVariable* Remote = IConsoleManager::Get().FindConsoleVariable(RemoteCVar);
		return Remote && Remote->GetBool();
	}

	static bool IsServerReady()
	{
		if (IsRemoteSignalling())
		{
			return true;
		}
		if (!IPixelStreaming2EditorModule::IsAvailable())
		{
			return false;
		}
		const TSharedPtr<UE::PixelStreaming2Servers::IServer> Server = IPixelStreaming2EditorModule::Get().GetSignallingServer();
		return Server.IsValid() && Server->HasLaunched();
	}

	static TSharedPtr<IPixelStreaming2Streamer> FindStreamer()
	{
		if (!IPixelStreaming2Module::IsAvailable())
		{
			return nullptr;
		}
		FString StreamerId;
		if (!FParse::Value(FCommandLine::Get(), TEXT("PixelStreamingID="), StreamerId) || StreamerId.IsEmpty())
		{
			StreamerId = TEXT("Editor");
		}
		return IPixelStreaming2Module::Get().FindStreamer(StreamerId);
	}

	static void RestoreSettings(FContext& C)
	{
		if (C.bOriginsChanged)
		{
			if (IConsoleVariable* Origins = IConsoleManager::Get().FindConsoleVariable(OriginsCVar))
			{
				Origins->SetWithCurrentPriority(*C.OldOrigins);
			}
			C.bOriginsChanged = false;
		}
		if (C.bPortChanged)
		{
			if (IPixelStreaming2EditorModule::IsAvailable())
			{
				IPixelStreaming2EditorModule::Get().SetViewerPort(C.OldPort);
			}
			C.bPortChanged = false;
		}
		C.bTriedFallbackPort = false;
	}

	static void FinishWaiters(bool bOk, const FString& Error)
	{
		FContext& C = Ctx();
		TArray<FDone> Waiters = MoveTemp(C.Waiters);
		C.Waiters.Reset();
		for (FDone& Waiter : Waiters)
		{
			if (Waiter)
			{
				Waiter(bOk, Error);
			}
		}
	}

	static void StopNow()
	{
		FContext& C = Ctx();
		if (C.StopTicker.IsValid())
		{
			FTSTicker::GetCoreTicker().RemoveTicker(C.StopTicker);
			C.StopTicker.Reset();
		}
		if (IsAvailable())
		{
			if (C.bStartedStream)
			{
				if (TSharedPtr<IPixelStreaming2Streamer> Streamer = FindStreamer())
				{
					Streamer->StopStreaming();
				}
			}
			if (C.bStartedServer)
			{
				IPixelStreaming2EditorModule::Get().StopSignalling(/*bForce=*/true);
			}
		}
		C.bStartedStream = false;
		C.bStartedServer = false;
		C.Mode.Reset();
		RestoreSettings(C);
	}

	static void Prepare(FContext& C, IPixelStreaming2EditorModule& Editor)
	{
		C.bPrepared = true;
		const TSharedPtr<UE::PixelStreaming2Servers::IServer> Server = Editor.GetSignallingServer();
		const bool bServerRunning = Server.IsValid() && Server->HasLaunched();
		if (bServerRunning || IsRemoteSignalling())
		{
			return;
		}

		const UOrchestratorBridgeSettings* Settings = GetDefault<UOrchestratorBridgeSettings>();
		const FString Wanted = Settings->StreamAllowedOrigins.TrimStartAndEnd();
		if (!Wanted.IsEmpty())
		{
			if (IConsoleVariable* Origins = IConsoleManager::Get().FindConsoleVariable(OriginsCVar))
			{
				C.OldOrigins = Origins->GetString();
				Origins->SetWithCurrentPriority(*Wanted);
				C.bOriginsChanged = true;
			}
		}
		if (Settings->StreamViewerPort > 0 && Settings->StreamViewerPort != Editor.GetViewerPort())
		{
			C.OldPort = Editor.GetViewerPort();
			Editor.SetViewerPort(Settings->StreamViewerPort);
			C.bPortChanged = true;
		}
		C.bStartedServer = true;
	}

	static void Kick(FContext& C, const TSharedPtr<IPixelStreaming2Streamer>& Streamer)
	{
		IPixelStreaming2EditorModule& Editor = IPixelStreaming2EditorModule::Get();
		if (!C.bPrepared)
		{
			Prepare(C, Editor);
		}
		C.LastKick = FPlatformTime::Seconds();
		++C.Kicks;
		Editor.StartStreaming(C.Type);
		C.bStartedStream = C.bStartedStream || Streamer->IsStreaming();
	}

	static bool TickStart(float)
	{
		FContext& C = Ctx();
		const double Now = FPlatformTime::Seconds();

		auto Fail = [&C](const FString& Why) -> bool
		{
			C.StartTicker.Reset();
			C.bPrepared = false;
			StopNow();
			FinishWaiters(false, Why);
			return false;
		};

		if (!IsAvailable())
		{
			return Fail(TEXT("Pixel Streaming 2 is not available in the editor"));
		}
		if (Now - C.StartedAt > StartTimeoutSeconds)
		{
			return Fail(TEXT("the stream didn't come up in time (see Output Log, LogPixelStreaming2)"));
		}

		const TSharedPtr<IPixelStreaming2Streamer> Streamer = FindStreamer();
		if (!Streamer.IsValid())
		{
			return true;  // wait until InitEditorStreaming finishes creating the "Editor" streamer
		}

		IPixelStreaming2EditorModule& Editor = IPixelStreaming2EditorModule::Get();
		if (C.bStartedServer && !IsRemoteSignalling())
		{
			const TSharedPtr<UE::PixelStreaming2Servers::IServer> Server = Editor.GetSignallingServer();
			if (Server.IsValid() && !Server->HasLaunched())
			{
				// PlayersWS failed to bind ViewerPort (commonly port 80 taken on Windows). Try 8080 once if default.
				if (!C.bTriedFallbackPort && GetDefault<UOrchestratorBridgeSettings>()->StreamViewerPort <= 0 && Editor.GetViewerPort() == 80)
				{
					C.bTriedFallbackPort = true;
					Server->Stop();
					if (!C.bPortChanged)
					{
						C.OldPort = 80;
						C.bPortChanged = true;
					}
					Editor.SetViewerPort(8080);
					Editor.StartSignalling();
					return true;
				}
				return Fail(FString::Printf(TEXT("Pixel Streaming could not bind HTTP port %d (or streamer port %d)"),
					Editor.GetViewerPort(), Editor.GetStreamerPort()));
			}
		}

		if (Streamer->IsConnected() && IsServerReady())
		{
			C.StartTicker.Reset();
			C.bPrepared = false;
			FinishWaiters(true, FString());
			return false;
		}

		if (!C.StopTicker.IsValid() && !Streamer->IsStreaming() && Now - C.LastKick >= KickIntervalSeconds)
		{
			if (C.Kicks >= MaxKicks)
			{
				return Fail(C.Type == EPixelStreaming2EditorStreamTypes::LevelEditorViewport
						? TEXT("Unreal wouldn't stream the level viewport (is one open and visible?)")
						: TEXT("Unreal wouldn't start streaming the editor (see Output Log, LogPixelStreaming2)"));
			}
			Kick(C, Streamer);
		}
		return true;
	}

	FState GetState()
	{
		FState State;
		if (!IsAvailable())
		{
			return State;
		}
		State.Port = IPixelStreaming2EditorModule::Get().GetViewerPort();
		if (Ctx().StopTicker.IsValid())
		{
			return State;
		}
		const TSharedPtr<IPixelStreaming2Streamer> Streamer = FindStreamer();
		if (!Streamer.IsValid() || !Streamer->IsConnected() || !IsServerReady())
		{
			return State;
		}
		State.bActive = true;
		if (Ctx().bStartedStream && !Ctx().Mode.IsEmpty())
		{
			State.Mode = Ctx().Mode;
		}
		else if (const TSharedPtr<IPixelStreaming2VideoProducer> Producer = Streamer->GetVideoProducer().Pin())
		{
			const FString What = Producer->ToString();
			State.Mode = What.Contains(TEXT("Viewport")) ? TEXT("level") : TEXT("full");
		}
		else
		{
			State.Mode = TEXT("full");
		}
		return State;
	}

	void Start(const FString& Mode, FDone OnDone)
	{
		FContext& C = Ctx();
		if (!IsAvailable())
		{
			OnDone(false, TEXT("Pixel Streaming 2 isn't enabled in this editor (Edit > Plugins > Pixel Streaming 2, then restart)"));
			return;
		}

		const bool bLevel = Mode.Equals(TEXT("level"), ESearchCase::IgnoreCase);
		const FString WantedMode = bLevel ? TEXT("level") : TEXT("full");
		const EPixelStreaming2EditorStreamTypes WantedType =
			bLevel ? EPixelStreaming2EditorStreamTypes::LevelEditorViewport : EPixelStreaming2EditorStreamTypes::Editor;

		if (bLevel && !(GEditor && GEditor->GetLevelViewportClients().Num() > 0))
		{
			OnDone(false, TEXT("no level viewport is open"));
			return;
		}

		if (C.StartTicker.IsValid())
		{
			if (C.bStartedStream && C.Type != WantedType)
			{
				C.Type = WantedType;
				C.Mode = WantedMode;
				IPixelStreaming2EditorModule::Get().StartStreaming(WantedType);
			}
			C.Waiters.Add(MoveTemp(OnDone));
			return;
		}

		const TSharedPtr<IPixelStreaming2Streamer> Streamer = FindStreamer();
		if (Streamer.IsValid() && Streamer->IsConnected() && IsServerReady() && !C.StopTicker.IsValid())
		{
			// If we started this stream and the requested mode changed ("full" <-> "level"), switch video producer live.
			if (C.bStartedStream && C.Mode != WantedMode)
			{
				C.Type = WantedType;
				C.Mode = WantedMode;
				IPixelStreaming2EditorModule::Get().StartStreaming(WantedType);
			}
			OnDone(true, FString());
			return;
		}

		C.Type = WantedType;
		C.Mode = WantedMode;
		C.Waiters.Add(MoveTemp(OnDone));
		C.bPrepared = false;
		C.bTriedFallbackPort = false;
		C.Kicks = 0;
		C.LastKick = 0.0;
		C.StartedAt = FPlatformTime::Seconds();
		C.StartTicker = FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateStatic(&TickStart), 0.25f);
	}

	void Stop()
	{
		FContext& C = Ctx();
		if (C.StartTicker.IsValid())
		{
			FTSTicker::GetCoreTicker().RemoveTicker(C.StartTicker);
			C.StartTicker.Reset();
			C.bPrepared = false;
			FinishWaiters(false, TEXT("stopped before it came up"));
		}
		if (!C.bStartedStream && !C.bStartedServer)
		{
			RestoreSettings(C);
			return;
		}
		if (!IsAvailable())
		{
			StopNow();
			return;
		}
		if (C.bStartedStream)
		{
			if (TSharedPtr<IPixelStreaming2Streamer> Streamer = FindStreamer())
			{
				Streamer->StopStreaming();
			}
			C.bStartedStream = false;
			C.Mode.Reset();
		}
		if (!C.bStartedServer)
		{
			RestoreSettings(C);
			return;
		}
		if (C.StopTicker.IsValid())
		{
			return;
		}
		C.StopRequestedAt = FPlatformTime::Seconds();
		C.StopTicker = FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateLambda([](float)
		{
			FContext& Context = Ctx();
			if (IsAvailable() && FPlatformTime::Seconds() - Context.StopRequestedAt < StopTimeoutSeconds)
			{
				const TSharedPtr<IPixelStreaming2Streamer> Streamer = FindStreamer();
				if (Streamer.IsValid() && Streamer->IsStreaming())
				{
					return true;
				}
			}
			Context.StopTicker.Reset();
			StopNow();
			return false;
		}), 0.25f);
	}

	void Shutdown()
	{
		FContext& C = Ctx();
		if (C.StartTicker.IsValid())
		{
			FTSTicker::GetCoreTicker().RemoveTicker(C.StartTicker);
			C.StartTicker.Reset();
			C.bPrepared = false;
			FinishWaiters(false, TEXT("the editor is closing"));
		}
		StopNow();
	}

#else  // !WITH_ORCHESTRATOR_PIXELSTREAMING2

	bool IsAvailable()
	{
		return false;
	}

	FState GetState()
	{
		return FState();
	}

	void Start(const FString&, FDone OnDone)
	{
		OnDone(false, TEXT("this Orchestrator Bridge was built without Pixel Streaming 2 (enable PixelStreaming2 in the project and rebuild)"));
	}

	void Stop()
	{
	}

	void Shutdown()
	{
	}

#endif
}
