// Package hub handles updating systems and serving the web UI.
package hub

import (
	"crypto/ed25519"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"os"
	"path"
	"reflect"
	"strings"
	"sync"

	"github.com/henrygd/beszel/internal/alerts"
	"github.com/henrygd/beszel/internal/email"
	"github.com/henrygd/beszel/internal/hub/config"
	"github.com/henrygd/beszel/internal/hub/heartbeat"
	"github.com/henrygd/beszel/internal/hub/systems"
	"github.com/henrygd/beszel/internal/hub/utils"
	"github.com/henrygd/beszel/internal/records"
	"github.com/henrygd/beszel/internal/users"

	"github.com/pocketbase/pocketbase"
	"github.com/pocketbase/pocketbase/core"
	"golang.org/x/crypto/ssh"
)

// Hub is the application. It embeds the PocketBase app and keeps references to subcomponents.
type Hub struct {
	core.App
	*alerts.AlertManager
	um                                             *users.UserManager
	rm                                             *records.RecordManager
	sm                                             *systems.SystemManager
	hb                                             *heartbeat.Heartbeat
	hbStop                                         chan struct{}
	ad                                             *agentDeploymentManager
	pubKey                                         string
	signer                                         ssh.Signer
	appURL                                         string
	cleanupMu                                      sync.Mutex
	cleanupRunning, cleanupPending, cleanupStopped bool
	cleanupWG                                      sync.WaitGroup
}

// applyLogLevelEnv honors BESZEL_LOG_LEVEL (debug|info|warn|error) for the
// stderr/slog mirror that packaged hubs capture in hub.log. PocketBase's own
// `_logs` table keeps its configured minimum level independent of this.
func applyLogLevelEnv(app core.App) {
	value, _ := utils.GetEnv("BESZEL_LOG_LEVEL")
	value = strings.ToLower(strings.TrimSpace(value))
	var level slog.Level
	switch value {
	case "debug":
		level = slog.LevelDebug
	case "", "info":
		level = slog.LevelInfo
	case "warn", "warning":
		level = slog.LevelWarn
	case "error":
		level = slog.LevelError
	default:
		app.Logger().Warn("Unknown BESZEL_LOG_LEVEL, keeping info", "value", value)
		return
	}
	slog.SetLogLoggerLevel(level)
}

// NewHub creates a new Hub instance with default configuration
func NewHub(app core.App) *Hub {
	applyLogLevelEnv(app)
	hub := &Hub{App: app}
	hub.AlertManager = alerts.NewAlertManager(hub)
	hub.um = users.NewUserManager(hub)
	hub.rm = records.NewRecordManager(hub)
	hub.sm = systems.NewSystemManager(hub)
	hub.ad = newAgentDeploymentManager(hub, func() string { return hub.pubKey })
	hub.ad.bind()
	hub.hb = heartbeat.New(app, utils.GetEnv)
	if hub.hb != nil {
		hub.hbStop = make(chan struct{})
	}
	_ = onAfterBootstrapAndMigrations(app, hub.initialize)
	return hub
}

// onAfterBootstrapAndMigrations ensures the provided function runs after the database is set up and migrations are applied.
// This is a workaround for behavior in PocketBase where onBootstrap runs before migrations, forcing use of onServe for this purpose.
// However, PB's tests.TestApp is already bootstrapped, generally doesn't serve, but does handle migrations.
// So this ensures that the provided function runs at the right time either way, after DB is ready and migrations are done.
func onAfterBootstrapAndMigrations(app core.App, fn func(app core.App) error) error {
	// pb tests.TestApp is already bootstrapped and doesn't serve
	if app.IsBootstrapped() {
		return fn(app)
	}
	// Must use OnServe because OnBootstrap appears to run before migrations, even if calling e.Next() before anything else
	app.OnServe().BindFunc(func(e *core.ServeEvent) error {
		if err := fn(e.App); err != nil {
			return err
		}
		return e.Next()
	})
	return nil
}

// StartHub sets up event handlers and starts the PocketBase server
func (h *Hub) StartHub() error {
	h.App.OnServe().BindFunc(func(e *core.ServeEvent) error {
		// sync systems with config
		if err := config.SyncSystems(e); err != nil {
			return err
		}
		// register middlewares
		h.registerMiddlewares(e)
		// register api routes
		if err := h.registerApiRoutes(e); err != nil {
			return err
		}
		// register cron jobs
		if err := h.registerCronJobs(e); err != nil {
			return err
		}
		// start server
		if err := h.startServer(e); err != nil {
			return err
		}
		syncLocalPortAssignments(e.App)
		// start system updates
		if err := h.sm.Initialize(); err != nil {
			return err
		}
		startLocalPortSync(e.App)
		if err := h.ad.startExisting(); err != nil {
			return err
		}
		// start heartbeat if configured
		if h.hb != nil {
			go h.hb.Start(h.hbStop)
		}
		return e.Next()
	})

	// TODO: move to users package
	// handle default values for user / user_settings creation
	h.App.OnRecordCreate("users").BindFunc(h.um.InitializeUserRole)
	h.App.OnRecordCreate("user_settings").BindFunc(h.um.InitializeUserSettings)
	h.App.OnRecordCreateRequest("user_settings").BindFunc(h.validateRetentionSetting)
	h.App.OnRecordUpdateRequest("user_settings").BindFunc(h.updateRetentionSetting)
	h.App.OnRecordAfterCreateSuccess("user_settings").BindFunc(h.retentionSaved)
	h.App.OnRecordAfterUpdateSuccess("user_settings").BindFunc(h.retentionSaved)
	h.App.OnTerminate().BindFunc(func(e *core.TerminateEvent) error {
		h.cleanupMu.Lock()
		h.cleanupStopped = true
		h.cleanupMu.Unlock()
		h.cleanupWG.Wait()
		return e.Next()
	})

	email.BindAuthEmails(h.App)

	pb, ok := h.App.(*pocketbase.PocketBase)
	if !ok {
		return errors.New("not a pocketbase app")
	}
	return pb.Start()
}

// initialize sets up initial configuration (collections, settings, etc.)
func (h *Hub) initialize(app core.App) error {
	// set general settings
	settings := app.Settings()
	// batch requests (for alerts)
	settings.Batch.Enabled = true
	// set URL if APP_URL env is set
	if appURL, isSet := utils.GetEnv("APP_URL"); isSet {
		h.appURL = appURL
		settings.Meta.AppURL = appURL
	}
	if err := app.Save(settings); err != nil {
		return err
	}
	// set auth settings
	return setCollectionAuthSettings(app)
}

// registerCronJobs sets up scheduled tasks
func (h *Hub) registerCronJobs(_ *core.ServeEvent) error {
	// delete old system_stats and alerts_history records once every hour
	h.Cron().MustAdd("delete old records", "8 * * * *", h.rm.DeleteOldRecords)
	// create longer records every 10 minutes
	h.Cron().MustAdd("create longer records", "*/10 * * * *", h.rm.CreateLongerRecords)
	return nil
}

// GetSSHKey generates key pair if it doesn't exist and returns signer
func (h *Hub) GetSSHKey(dataDir string) (ssh.Signer, error) {
	if h.signer != nil {
		return h.signer, nil
	}

	if dataDir == "" {
		dataDir = h.DataDir()
	}

	privateKeyPath := path.Join(dataDir, "id_ed25519")

	// check if the key pair already exists
	existingKey, err := os.ReadFile(privateKeyPath)
	if err == nil {
		private, err := ssh.ParsePrivateKey(existingKey)
		if err != nil {
			return nil, fmt.Errorf("failed to parse private key: %s", err)
		}
		pubKeyBytes := ssh.MarshalAuthorizedKey(private.PublicKey())
		h.pubKey = strings.TrimSuffix(string(pubKeyBytes), "\n")
		return private, nil
	} else if !os.IsNotExist(err) {
		// File exists but couldn't be read for some other reason
		return nil, fmt.Errorf("failed to read %s: %w", privateKeyPath, err)
	}

	// Generate the Ed25519 key pair
	_, privKey, err := ed25519.GenerateKey(nil)
	if err != nil {
		return nil, err
	}
	privKeyPem, err := ssh.MarshalPrivateKey(privKey, "")
	if err != nil {
		return nil, err
	}

	if err := os.WriteFile(privateKeyPath, pem.EncodeToMemory(privKeyPem), 0600); err != nil {
		return nil, fmt.Errorf("failed to write private key to %q: err: %w", privateKeyPath, err)
	}

	// These are fine to ignore the errors on, as we've literally just created a crypto.PublicKey | crypto.Signer
	sshPrivate, _ := ssh.NewSignerFromSigner(privKey)
	pubKeyBytes := ssh.MarshalAuthorizedKey(sshPrivate.PublicKey())
	h.pubKey = strings.TrimSuffix(string(pubKeyBytes), "\n")

	h.Logger().Info("ed25519 key pair generated successfully.")
	h.Logger().Info("Saved to: " + privateKeyPath)

	return sshPrivate, err
}

// MakeLink formats a link with the app URL and path segments.
// Only path segments should be provided.
func (h *Hub) MakeLink(parts ...string) string {
	base := strings.TrimSuffix(h.Settings().Meta.AppURL, "/")
	for _, part := range parts {
		if part == "" {
			continue
		}
		base = fmt.Sprintf("%s/%s", base, url.PathEscape(part))
	}
	return base
}

func retentionValue(record *core.Record) any {
	var fields map[string]any
	_ = record.UnmarshalJSONField("settings", &fields)
	return fields["retentionDays"]
}

func (h *Hub) updateRetentionSetting(e *core.RecordRequestEvent) error {
	// The form was bound before this hook. Read the current JSON in the write
	// transaction so a concurrent preferences edit cannot restore stale retention.
	app := e.App
	defer func() { e.App = app }()
	return app.RunInTransaction(func(tx core.App) error {
		current, err := tx.FindRecordById("user_settings", e.Record.Id)
		if err != nil {
			return err
		}
		if e.Record.GetString("user") != current.GetString("user") {
			return e.ForbiddenError("Settings cannot be transferred to another user.", nil)
		}
		e.App = tx
		e.Record = current
		return h.validateRetentionSetting(e)
	})
}

func (h *Hub) validateRetentionSetting(e *core.RecordRequestEvent) error {
	info, err := e.RequestInfo()
	if err != nil {
		return err
	}
	raw, present := info.Body["settings"]
	if !present {
		return e.Next()
	}
	payload, err := json.Marshal(raw)
	var fields map[string]any
	if err != nil || json.Unmarshal(payload, &fields) != nil || fields == nil {
		return e.BadRequestError("Settings must be an object.", nil)
	}
	old := retentionValue(e.Record.Original())
	value, provided := fields["retentionDays"]
	if !provided && old != nil {
		fields["retentionDays"] = old
		value = old
	}
	if provided && value != nil {
		days, ok := value.(float64)
		if !ok || days < records.MinRetentionDays || days > records.MaxRetentionDays || days != float64(int(days)) {
			return e.BadRequestError(fmt.Sprintf("retentionDays must be an integer between %d and %d.", records.MinRetentionDays, records.MaxRetentionDays), nil)
		}
	}
	if !reflect.DeepEqual(value, old) && (e.Auth == nil || e.Auth.GetString("role") != "admin") {
		return e.ForbiddenError("Only admins can change data retention settings.", nil)
	}
	e.Record.Set("settings", fields)
	return e.Next()
}

// PocketBase fires success hooks after the outer transaction commits.
func (h *Hub) retentionSaved(e *core.RecordEvent) error {
	if !reflect.DeepEqual(retentionValue(e.Record.Original()), retentionValue(e.Record)) {
		user, err := e.App.FindRecordById("users", e.Record.GetString("user"))
		if err == nil && user.GetString("role") == "admin" {
			h.scheduleRetentionCleanup()
		}
	}
	return e.Next()
}

func (h *Hub) scheduleRetentionCleanup() {
	h.cleanupMu.Lock()
	defer h.cleanupMu.Unlock()
	if h.cleanupStopped {
		return
	}
	if h.cleanupRunning {
		h.cleanupPending = true
		return
	}
	h.cleanupRunning = true
	h.cleanupWG.Go(func() {
		for {
			h.rm.DeleteOldRecords()
			h.cleanupMu.Lock()
			if !h.cleanupPending {
				h.cleanupRunning = false
				h.cleanupMu.Unlock()
				return
			}
			h.cleanupPending = false
			h.cleanupMu.Unlock()
		}
	})
}
