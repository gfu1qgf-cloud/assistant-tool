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


def make_seven_zip(path, *, password=None):
    from py7zr import SevenZipFile

    with SevenZipFile(path, 'w', password=password) as archive:
        archive.writestr(b'test', 'a/file.txt')
        archive.writestr(b'', '空.txt')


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

    def test_seven_zip_keeps_nested_and_empty_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            original=root/'素材.7z'
            make_seven_zip(original)
            self.assertEqual(finish_download(original,False),(original,False))
            self.assertTrue(original.is_file())
            self.assertEqual(finish_download(original,True),(root/'素材',True))
            self.assertEqual((root/'素材/a/file.txt').read_bytes(),b'test')
            self.assertEqual((root/'素材/空.txt').read_bytes(),b'')
            self.assertFalse(original.exists())

    def test_seven_zip_leaves_original_on_password_damage_or_cancellation(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for case in ('encrypted','damaged','canceled'):
                with self.subTest(case=case):
                    original=root/f'{case}.7z'
                    make_seven_zip(original,password='test-only' if case=='encrypted' else None)
                    if case=='damaged':
                        original.write_bytes(original.read_bytes()[:40])
                    cancelled=None
                    if case=='canceled':
                        cancelled=lambda: any(root.glob('.inventory-unpack-*/a/file.txt'))
                    self.assertEqual(finish_download(original,True,cancelled=cancelled),(original,False))
                    self.assertTrue(original.is_file())
                    self.assertFalse((root/case).exists())
            self.assertEqual(len(list(root.iterdir())),3)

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
            for ext,create in (('zip',make_zip),('7z',make_seven_zip)):
                for enabled in (False,True):
                    with self.subTest(ext=ext,enabled=enabled):
                        stage=root/f'{ext}-{enabled}'
                        stage.mkdir()
                        store=InventoryStore(root/'inventory.json',root,auto_extract=enabled)
                        def fake_download(_url,folder,**_opts):
                            create(folder/f'素材.{ext}')
                        with patch('model.InventoryManager.download_google_drive_source',side_effect=fake_download):
                            store._copy_material_sources([{'type':'google_drive','value':'fake','label':'fake'}],stage)
                        self.assertEqual((stage/f'素材.{ext}').exists(),not enabled)
                        self.assertEqual((stage/'素材/a/file.txt').exists(),enabled)

    def test_sync_treats_extracted_folder_as_present_without_redownloading(self):
        for ext,create in (('zip',make_zip),('7z',make_seven_zip)):
            with self.subTest(ext=ext), tempfile.TemporaryDirectory() as temp:
                root=Path(temp)
                state=MaterialSyncStateStore(root/'state.json')
                fake=_Service()
                fake.item.update(name=f'素材.{ext}',mimeType='application/octet-stream')
                settings={'folder_url':'https://drive.google.com/drive/folders/root-1','local_dir':str(root/'downloads')}
                def download(_service,item,folder,**_opts):
                    out=folder/item['name']
                    create(out)
                    return out
                with patch('model.MaterialDriveSync._download_item',side_effect=download) as request:
                    first=sync_material_drive_folder(settings,state,service_factory=lambda:fake)
                    again=sync_material_drive_folder(settings,state,service_factory=lambda:fake)
                    request.assert_called_once()
                self.assertTrue(Path(first['downloaded'][0]).is_dir())
                self.assertEqual(again['state']['files']['file-1']['local_status'],'present')
        self.assertTrue(normalize_material_sync_settings({})['auto_extract'])
        self.assertFalse(normalize_material_sync_settings({'inventory_auto_extract_archives':False})['auto_extract'])
