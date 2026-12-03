Ext.define('SYNO.SDS.VmwareBackup.Instance', {
    extend: 'SYNO.SDS.AppInstance',
    appWindowName: 'SYNO.SDS.VmwareBackup.Main',
    constructor: function () {
        this.callParent(arguments);
    }
});

Ext.define('SYNO.SDS.VmwareBackup.Main', {
    extend: 'SYNO.SDS.AppWindow',
    constructor: function (cfg) {
        cfg = cfg || {};
        this.appInstance = cfg.appInstance;
        var config = Ext.apply({
            resizable: true,
            maximizable: true,
            minimizable: true,
            width: 1100,
            height: 680,
            minWidth: 780,
            minHeight: 480,
            layout: 'fit',
            help: 'SYNO.SDS._ThirdParty.App.VmwareBackup',
            items: [
                new Ext.BoxComponent({
                    height: '100%',
                    html: '<iframe title="VMware Backup" src="/webman/3rdparty/VmwareBackup/index.html?_ts=' + new Date().getTime() + '" frameborder="0" width="100%" height="100%" style="display:block;border:0;"></iframe>'
                })
            ]
        }, cfg);
        this.callParent([config]);
        this.onClickHelp = function () {
            var lang = 'rus';
            try {
                if (SYNO.SDS.Session && SYNO.SDS.Session.lang === 'enu') lang = 'enu';
            } catch (e) {}
            var win = new Ext.Window({
                title: 'Synology VMware Backup & Restore',
                width: 920,
                height: 640,
                modal: true,
                layout: 'fit',
                html: '<iframe title="Справка" src="/webman/3rdparty/VmwareBackup/help/' + lang + '/viewer.html" style="width:100%;height:100%;border:0;background:#fff;"></iframe>'
            });
            win.show();
        };
    }
});
