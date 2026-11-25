from io import BytesIO
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from model.InventoryArchive import finish_download, unpack_download
from model.InventoryManager import InventoryStore
from model.MaterialDriveSync import MaterialSyncStateStore, normalize_material_sync_settings, sync_material_drive_folder
from qt_compat import QtWidgets
from test_material_drive_sync import _Service


def make_zip(path, name='a/file.txt', value='test'):
    with ZipFile(path,'w') as archive:
        archive.writestr(name,value)


class InventoryArchiveTests(unittest.TestCase):
    def test_settings_checkbox_defaults_on_and_persists_opt_out(self):
        from app_plugins.builtin.inventory import InventorySettingsPage

        app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        page=InventorySettingsPage()
        config={}
        page.load_config(config)
        self.assertTrue(page.extract_archives.isChecked())
        page.extract_archives.setChecked(False)
        page.update_config(config)
        self.assertIs(config['inventory_auto_extract_archives'],False)
        page.load_config(config)
        self.assertFalse(page.extract_archives.isChecked())
        page.widget.close()
        app.processEvents()

    def test_tar_gzip_extracts_and_tar_links_remain_untouched(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            original=root/'素材.tar.gz'
            with tarfile.open(original,'w:gz') as archive:
                item=tarfile.TarInfo('nested/test.txt')
                item.size=4
                archive.addfile(item,BytesIO(b'test'))
            self.assertEqual(finish_download(original,True),(root/'素材',True))
            self.assertEqual((root/'素材/nested/test.txt').read_bytes(),b'test')
            self.assertFalse(original.exists())

            original=root/'link.tar'
            with tarfile.open(original,'w') as archive:
                item=tarfile.TarInfo('nested/link')
                item.type=tarfile.SYMTYPE
                item.linkname='../outside'
                archive.addfile(item)
            self.assertEqual(finish_download(original,True),(original,False))
            self.assertTrue(original.is_file())
            self.assertFalse((root/'link').exists())

    def test_same_name_directory_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            previous=root/'素材'
            previous.mkdir()
            (previous/'旧文件.txt').write_text('keep',encoding='utf-8')
            archive=root/'素材.zip'
            make_zip(archive)
            target=unpack_download(archive)
            self.assertEqual(target,root/'素材 (2)')
            self.assertEqual((target/'a/file.txt').read_text(),'test')
            self.assertFalse(archive.exists())
            self.assertTrue((previous/'旧文件.txt').is_file())

    def test_unsafe_damaged_and_canceled_archives_remain(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for name in ('../escape.txt','C:/escape.txt','nested/CON.txt'):
                with self.subTest(name=name):
                    original=root/'unsafe.zip'
                    make_zip(original,name)
                    self.assertEqual(finish_download(original,True),(original,False))
                    self.assertTrue(original.is_file())
            bad=root/'bad.zip'
            bad.write_bytes(b'corrupt')
            self.assertEqual(finish_download(bad,True),(bad,False))
            cancelled=root/'cancelled.zip'
            make_zip(cancelled)
            self.assertEqual(finish_download(cancelled,True,cancelled=lambda:True),(cancelled,False))
            self.assertEqual(len(list(root.iterdir())),3)

    def test_normal_inventory_drive_import_extracts_download_not_source_and_can_disable(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for enabled in (False,True):
                stage=root/str(enabled)
                stage.mkdir()
                store=InventoryStore(root/'inventory.json',root,auto_extract=enabled)
                def fake_download(_url,folder,**_opts):
                    make_zip(folder/'素材.zip')
                with patch('model.InventoryManager.download_google_drive_source',side_effect=fake_download):
                    store._copy_material_sources([{'type':'google_drive','value':'fake','label':'fake'}],stage)
                self.assertEqual((stage/'素材.zip').exists(),not enabled)
                self.assertEqual((stage/'素材/a/file.txt').exists(),enabled)

    def test_sync_treats_extracted_folder_as_present_without_redownloading(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            state=MaterialSyncStateStore(root/'state.json')
            fake=_Service()
            fake.item.update(name='素材.zip',mimeType='application/zip')
            settings={'folder_url':'https://drive.google.com/drive/folders/root-1','local_dir':str(root/'downloads')}
            def download(_service,item,folder,**_opts):
                out=folder/item['name']
                make_zip(out)
                return out
            with patch('model.MaterialDriveSync._download_item',side_effect=download) as request:
                first=sync_material_drive_folder(settings,state,service_factory=lambda:fake)
                again=sync_material_drive_folder(settings,state,service_factory=lambda:fake)
                request.assert_called_once()
            self.assertTrue(Path(first['downloaded'][0]).is_dir())
            self.assertEqual(again['state']['files']['file-1']['local_status'],'present')
            self.assertTrue(normalize_material_sync_settings({})['auto_extract'])
            self.assertFalse(normalize_material_sync_settings({'inventory_auto_extract_archives':False})['auto_extract'])
